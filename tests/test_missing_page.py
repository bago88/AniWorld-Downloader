"""The missing episodes page.

The sites are never contacted: the series model is a stand-in that counts how
often it is asked, and the background scan runs in the test's own thread.
"""

import json
import os
import re
import time
from types import SimpleNamespace

import pytest

from aniworld.web import db, missing

SERIES = "https://aniworld.to/anime/stream/example"
OTHER = "https://aniworld.to/anime/stream/other"
FOLDER = "Example (2020) [imdbid-tt1]"
LINK_FROM_FILE = missing._link_from_file


def _episode(season, number, languages, url_base=SERIES):
    url = f"{url_base}/staffel-{season}/episode-{number}"
    return SimpleNamespace(
        url=url,
        episode_number=number,
        season_episode_number=number,
        listed_episode_number=number,
    ), (url, languages)


def _season(number, episodes, url_base=SERIES, are_movies=False):
    built = [_episode(number, n, languages, url_base) for n, languages in episodes]
    return SimpleNamespace(
        url=f"{url_base}/staffel-{number}",
        season_number=number,
        are_movies=are_movies,
        episodes=[episode for episode, _ in built],
        episode_languages=dict(flags for _, flags in built),
    )


def _example():
    """Season 1: 1-2 on disk, 3 out in German Dub, 4 not out yet.
    Season 2: two episodes in German Sub only. Movies: one in both."""
    return SimpleNamespace(
        title="Example",
        seasons=[
            _season(
                1,
                [
                    (1, ["German Dub"]),
                    (2, ["German Dub"]),
                    (3, ["German Dub"]),
                    (4, []),
                ],
            ),
            _season(2, [(1, ["German Sub"]), (2, ["German Sub"])]),
            _season(0, [(1, ["German Dub", "German Sub"])], are_movies=True),
        ],
    )


def _other():
    return SimpleNamespace(
        title="Other",
        seasons=[_season(1, [(1, ["German Sub"]), (2, ["German Sub"])], OTHER)],
    )


@pytest.fixture
def site(monkeypatch):
    """Serve the stand-in series and count the series pages read."""
    served = SimpleNamespace(fetched=[], catalogue={SERIES: _example, OTHER: _other})

    def series_cls(url):
        served.fetched.append(url)
        return served.catalogue[url]()

    def resolve(url):
        if not url.startswith("https://aniworld.to/"):
            raise ValueError(f"Unsupported URL: {url}")
        return SimpleNamespace(name="AniWorld", series_cls=series_cls)

    monkeypatch.setattr(missing, "resolve_provider", resolve)
    return served


@pytest.fixture(autouse=True)
def inline_scan(monkeypatch):
    """Run the background scan right away, without pauses or probing files."""
    missing.reset()
    monkeypatch.setattr(missing, "start_scan_thread", missing.run_scan)
    monkeypatch.setattr(missing, "start_site_worker", missing._site_worker)
    monkeypatch.setattr(missing, "REQUEST_PAUSE", 0)
    monkeypatch.setattr(missing, "REQUEST_PAUSE_WHILE_DOWNLOADING", 0)
    monkeypatch.setattr(missing, "probe_language", lambda copy: None)
    monkeypatch.setattr(missing, "_feed_sources", lambda: ())
    monkeypatch.setattr(missing, "_link_from_file", lambda copy: None)
    yield
    missing.reset()


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("ANIWORLD_MISSING_PAGE", "1")


@pytest.fixture
def log(monkeypatch):
    lines = []

    class Recorder:
        def info(self, message, *args):
            lines.append(message % args)

        warning = exception = info

    monkeypatch.setattr(missing, "logger", Recorder())
    return lines


def _put_files(folder, season, *numbers):
    target = folder / f"Season {season:02d}"
    target.mkdir(parents=True, exist_ok=True)
    for number in numbers:
        (target / f"Example S{season:02d}E{number:03d}.mkv").write_bytes(b"x")


@pytest.fixture
def library(downloads):
    """Example with S01E01-02 on disk, downloaded here before in German Dub."""
    folder = downloads / FOLDER
    _put_files(folder, 1, 1, 2)
    db.add_to_queue(
        title="Example",
        series_url=SERIES,
        episodes=[f"{SERIES}/staffel-1/episode-1"],
        language="German Dub",
        provider="VOE",
    )
    db.set_queue_status(db.get_queue()[0]["id"], "completed")
    return folder


def _series(overview, title="Example"):
    return next(entry for entry in overview["series"] if entry.get("title") == title)


def _key(folder):
    return f"0||{folder.name}"


# ---------------------------------------------------------------------------
# Feature flag
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/missing"),
        ("get", "/api/missing"),
        ("get", "/api/missing/status"),
        ("post", "/api/missing/scan"),
        ("post", "/api/missing/queue"),
        ("post", "/api/missing/ignore"),
        ("post", "/api/missing/link"),
    ],
)
def test_page_and_api_are_gone_while_the_flag_is_off(client, method, path):
    assert getattr(client, method)(path, json={}).status_code == 404


def test_nav_links_the_page_only_when_enabled(client, monkeypatch):
    assert "/missing" not in client.get("/queue").get_data(as_text=True)
    monkeypatch.setenv("ANIWORLD_MISSING_PAGE", "1")
    assert 'href="/missing"' in client.get("/queue").get_data(as_text=True)
    assert client.get("/missing").status_code == 200


def test_the_details_link_opens_the_series_without_queue_title_links(client, enabled):
    html = client.get("/", query_string={"series": SERIES}).get_data(as_text=True)
    config = re.search(
        r'id="site-config" type="application/json">(.*?)</script>', html, re.DOTALL
    )
    linked = json.loads(config.group(1))["LINKED_SERIES"]
    assert linked == {"url": SERIES, "site": "aniworld"}


def test_the_flag_survives_the_settings_api(client):
    assert client.put("/api/settings", json={"missing_page": True}).status_code == 200
    assert client.get("/api/settings").get_json()["missing_page"] is True
    exported = client.get("/api/settings/env").get_data(as_text=True)
    assert "ANIWORLD_MISSING_PAGE=1" in exported
    client.put("/api/settings", json={"missing_page": False})
    assert client.get("/missing").status_code == 404


# ---------------------------------------------------------------------------
# Scan and cache
# ---------------------------------------------------------------------------
def test_a_scan_lists_released_episodes_that_are_not_on_disk(library, site, log):
    missing.request_scan()
    entry = _series(missing.overview())

    assert site.fetched == [SERIES]
    assert entry["folder"] == FOLDER
    assert entry["series_url"] == SERIES
    assert entry["language"] == "German Dub", "the language of the last download"
    # S01E03, S02E01-02 and the movie; S01E04 is not out yet
    assert entry["missing"] == 4
    assert [(s["number"], s["missing"]) for s in entry["seasons"]] == [
        (1, 1),
        (2, 2),
        (0, 1),
    ]
    assert entry["languages"] == {"German Dub": 2, "German Sub": 3}
    assert log[-1].startswith("Missing scan: 1 series checked, 1 with missing")


def test_a_season_with_nothing_out_yet_is_not_listed(library, site):
    site.catalogue[SERIES] = lambda: SimpleNamespace(
        title="Example", seasons=[_season(1, [(1, ["German Dub"]), (3, []), (4, [])])]
    )
    missing.request_scan()
    assert missing.overview()["series"] == []


def test_cached_results_are_shown_without_asking_the_site_again(library, site):
    missing.request_scan()
    missing.request_scan()
    missing.overview()
    assert site.fetched == [SERIES]


def test_an_old_result_is_checked_again(library, site):
    missing.request_scan()
    check = db.missing_checks()[_key(library)]
    old = time.time() - missing.recheck_after() - 1
    db.save_missing_check(check["folder_key"], SERIES, old, result=check["result"])

    assert _series(missing.overview())["stale"] is True
    missing.request_scan()
    assert site.fetched == [SERIES, SERIES]


def test_check_again_asks_the_site_for_that_series_only(library, site, downloads):
    _put_files(downloads / "Other (2021)", 1, 1)
    db.add_to_queue(
        title="Other",
        series_url=OTHER,
        episodes=["x"],
        language="German Sub",
        provider="VOE",
    )
    missing.request_scan()
    assert sorted(site.fetched) == [SERIES, OTHER]

    missing.request_scan(keys={_key(library)}, stale_only=False)
    assert sorted(site.fetched) == [SERIES, SERIES, OTHER]


def test_a_new_file_on_disk_shows_without_a_new_check(library, site):
    missing.request_scan()
    assert _series(missing.overview())["missing"] == 4

    _put_files(library, 1, 3)
    season_folder = library / "Season 01"
    later = time.time() + 5
    os.utime(season_folder, (later, later))

    assert _series(missing.overview())["missing"] == 3
    assert site.fetched == [SERIES]


def test_a_failed_check_is_shown_and_retried_sooner(library, site, monkeypatch):
    def broken(url):
        raise RuntimeError("blocked")

    provider = SimpleNamespace(name="AniWorld", series_cls=broken)
    monkeypatch.setattr(missing, "resolve_provider", lambda url: provider)
    missing.request_scan()
    entry = missing.overview()["series"][0]
    assert entry["error"] == "blocked"

    check = db.missing_checks()[_key(library)]
    assert not missing._is_stale(check, SERIES, check["checked_at"] + 60)
    assert missing._is_stale(
        check, SERIES, check["checked_at"] + missing.ERROR_RETRY_AFTER
    )


# ---------------------------------------------------------------------------
# Folders and their series
# ---------------------------------------------------------------------------
def test_a_folder_never_downloaded_here_needs_a_link(downloads, site):
    _put_files(downloads / FOLDER, 1, 1)
    overview = missing.overview()
    assert overview["unlinked"] == [
        {"key": f"0||{FOLDER}", "folder": FOLDER, "location": "Default"}
    ]
    assert site.fetched == []


def test_a_link_set_by_hand_is_checked_right_away(client, enabled, downloads, site):
    _put_files(downloads / FOLDER, 1, 1)
    key = f"0||{FOLDER}"

    refused = client.post(
        "/api/missing/link", json={"key": key, "url": "https://example.com/x"}
    )
    assert refused.status_code == 400

    linked = client.post(
        "/api/missing/link", json={"key": key, "url": f"{SERIES}/staffel-2"}
    )
    assert linked.get_json()["series_url"] == SERIES
    assert site.fetched == [SERIES]
    assert client.get("/api/missing").get_json()["unlinked"] == []


def test_the_folder_a_download_went_into_identifies_the_series(downloads, site):
    folder = downloads / "Renamed by hand"
    _put_files(folder, 1, 1)
    db.add_to_queue(
        title="Example",
        series_url=SERIES,
        episodes=["x"],
        language="German Sub",
        provider="VOE",
        series_folder=str(folder),
    )
    missing.request_scan()
    assert _series(missing.overview())["folder"] == "Renamed by hand"


# ---------------------------------------------------------------------------
# Ignored seasons
# ---------------------------------------------------------------------------
def test_an_ignored_season_leaves_the_list(client, enabled, library, site):
    missing.request_scan()
    client.post(
        "/api/missing/ignore",
        json={"folder": FOLDER, "season": 2, "reason": "numbered differently"},
    )

    overview = client.get("/api/missing").get_json()
    entry = _series(overview)
    assert [s["number"] for s in entry["seasons"]] == [1, 0]
    assert entry["missing"] == 2
    assert overview["ignored"] == [
        {"folder": FOLDER, "season": 2, "reason": "numbered differently"}
    ]


def test_a_series_with_only_ignored_seasons_missing_disappears(
    client, enabled, library, site
):
    missing.request_scan()
    for season in (0, 1, 2):
        client.post("/api/missing/ignore", json={"folder": FOLDER, "season": season})
    assert client.get("/api/missing").get_json()["series"] == []

    client.delete("/api/missing/ignore", json={"folder": FOLDER, "season": 2})
    assert _series(client.get("/api/missing").get_json())["missing"] == 2


# ---------------------------------------------------------------------------
# Queueing
# ---------------------------------------------------------------------------
@pytest.fixture
def two_series(library, site, downloads):
    _put_files(downloads / "Other (2021)", 1, 1)
    db.add_to_queue(
        title="Other",
        series_url=OTHER,
        episodes=["x"],
        language="German Sub",
        provider="VOE",
    )
    for item in db.get_queue():
        db.set_queue_status(item["id"], "completed")
    missing.request_scan()
    return library


def test_the_button_queues_only_that_series_in_the_chosen_language(
    client, enabled, two_series, log
):
    response = client.post(
        "/api/missing/queue",
        json={"key": _key(two_series), "language": "German Sub"},
    )
    assert response.status_code == 200
    assert response.get_json()["episodes"] == 3

    item = db.get_queue_item(response.get_json()["queue_id"])
    assert item["series_url"] == SERIES
    assert item["language"] == "German Sub"
    assert item["source"] == "missing"
    assert item["series_folder"] == str(two_series)
    assert item["custom_path_id"] is None
    assert json.loads(item["episodes"]) == [
        f"{SERIES}/staffel-2/episode-1",
        f"{SERIES}/staffel-2/episode-2",
        f"{SERIES}/staffel-0/episode-1",
    ]
    assert "Queued 3 missing episodes of Example from missing page" in log


def test_ignored_seasons_are_not_queued(client, enabled, two_series):
    client.post("/api/missing/ignore", json={"folder": FOLDER, "season": 2})
    response = client.post(
        "/api/missing/queue", json={"key": _key(two_series), "language": "German Sub"}
    )
    assert response.get_json()["episodes"] == 1


def test_the_same_series_is_not_queued_twice(client, enabled, two_series):
    body = {"key": _key(two_series), "language": "German Dub"}
    assert client.post("/api/missing/queue", json=body).status_code == 200
    assert client.post("/api/missing/queue", json=body).status_code == 409
    assert _series(client.get("/api/missing").get_json())["queued"] is True


def test_nothing_is_queued_when_no_missing_episode_is_out_in_that_language(
    client, enabled, two_series
):
    response = client.post(
        "/api/missing/queue",
        json={"key": _key(two_series), "language": "English Dub"},
    )
    assert response.status_code == 400
    assert all(item["source"] != "missing" for item in db.get_queue())


# ---------------------------------------------------------------------------
# What is due
# ---------------------------------------------------------------------------
def _age(folder, seconds):
    """Make the stored check of a folder look older."""
    check = db.missing_checks()[_key(folder)]
    db.save_missing_check(
        check["folder_key"],
        check["series_url"],
        check["checked_at"] - seconds,
        result=check["result"],
    )


@pytest.fixture
def feed(monkeypatch):
    """The AniWorld new-episodes page, as a list of episode URLs to fill."""
    listed = []

    def read():
        return [{"url": url} for url in listed]

    monkeypatch.setattr(missing, "_feed_sources", lambda: (("AniWorld", read),))
    return listed


def test_a_series_on_the_new_episodes_page_is_checked_again(library, site, feed):
    feed.append(f"{OTHER}/staffel-1/episode-3")
    missing.request_scan()
    missing.request_scan()
    assert site.fetched == [SERIES], "nothing new for Example yet"

    _age(library, 60)
    feed.append(f"{SERIES}/staffel-1/episode-5")
    missing._schedule.feed_read_at.clear()
    missing.request_scan()
    assert site.fetched == [SERIES, SERIES]

    missing._schedule.feed_read_at.clear()
    missing.request_scan()
    assert site.fetched == [SERIES, SERIES], "the same entry counts once"


def test_entries_seen_right_after_a_start_only_renew_older_checks(library, site, feed):
    missing.request_scan()
    feed.append(f"{SERIES}/staffel-1/episode-5")
    missing._schedule.feed_read_at.clear()
    missing._schedule.feed_seen.clear()
    missing.request_scan()
    assert site.fetched == [SERIES], "checked just now, so already up to date"

    missing.reset()
    _age(library, missing.FIRST_FEED_GRACE + 60)
    missing.request_scan()
    assert site.fetched == [SERIES, SERIES]


def test_a_changed_folder_is_checked_again(library, site):
    missing.request_scan()
    _put_files(library, 1, 3)
    later = time.time() + 5
    os.utime(library / "Season 01", (later, later))

    missing.request_scan()
    assert site.fetched == [SERIES, SERIES]
    missing.request_scan()
    assert site.fetched == [SERIES, SERIES]


def test_the_oldest_checks_are_renewed_a_share_per_day(monkeypatch):
    monkeypatch.setenv("ANIWORLD_MISSING_RECHECK_DAYS", "7")
    assert missing._spread_share(70, 1000.0) == 0, "starts counting now"
    assert missing._spread_share(70, 1000.0 + missing.DAY / 2) == 5
    assert missing._spread_share(70, 1000.0 + missing.DAY) == 5
    assert missing._spread_share(70, 1000.0 + 30 * missing.DAY) == 10, (
        "at most one day's share after a long break"
    )


def test_the_spread_picks_the_oldest_checks(library, site, downloads, monkeypatch):
    _put_files(downloads / "Other (2021)", 1, 1)
    db.add_to_queue(
        title="Other",
        series_url=OTHER,
        episodes=["x"],
        language="German Sub",
        provider="VOE",
    )
    missing.request_scan()
    assert sorted(site.fetched) == [SERIES, OTHER]
    _age(library, 3600)
    monkeypatch.setattr(missing, "_spread_share", lambda total, now: 1)

    missing.request_scan()
    assert sorted(site.fetched) == [SERIES, SERIES, OTHER]


def test_the_recheck_days_setting_is_read_and_bounded(monkeypatch):
    monkeypatch.setenv("ANIWORLD_MISSING_RECHECK_DAYS", "3")
    assert missing.recheck_after() == 3 * missing.DAY
    monkeypatch.setenv("ANIWORLD_MISSING_RECHECK_DAYS", "0")
    assert missing.recheck_after() == missing.DAY
    monkeypatch.setenv("ANIWORLD_MISSING_RECHECK_DAYS", "soon")
    assert missing.recheck_after() == 7 * missing.DAY


def test_the_background_scan_flag_survives_the_settings_api(client):
    response = client.put("/api/settings", json={"missing_auto_scan": True})
    assert response.status_code == 200
    assert client.get("/api/settings").get_json()["missing_auto_scan"] is True
    exported = client.get("/api/settings/env").get_data(as_text=True)
    assert "ANIWORLD_MISSING_AUTO_SCAN=1" in exported
    assert "ANIWORLD_MISSING_RECHECK_DAYS=7" in exported


# ---------------------------------------------------------------------------
# Hiccups and pacing
# ---------------------------------------------------------------------------
def test_a_server_hiccup_keeps_the_last_result_and_is_tried_later(
    library, site, monkeypatch, log
):
    missing.request_scan()
    up = missing.resolve_provider

    def down(url):
        site.fetched.append(url)
        raise RuntimeError("502 Server Error: Bad Gateway for url: x")

    monkeypatch.setattr(
        missing,
        "resolve_provider",
        lambda url: SimpleNamespace(name=up(url).name, series_cls=down),
    )
    key = _key(library)
    missing.request_scan(keys={key}, stale_only=False)
    entry = _series(missing.overview())
    assert entry["missing"] == 4 and not entry["error"]
    assert any("checked again in 30 min" in line for line in log)

    missing.request_scan()
    assert len(site.fetched) == 2, "not due before the pause is over"

    for _ in range(missing.TRANSIENT_RETRIES - 1):
        tries = missing._schedule.retries[key][0]
        missing._schedule.retries[key] = (tries, 0)
        missing.request_scan()

    assert len(site.fetched) == 1 + missing.TRANSIENT_RETRIES
    assert missing.overview()["series"][0]["error"].startswith("502 Server Error")
    assert any("could not be checked: 502" in line for line in log)
    assert key not in missing._schedule.retries


def test_a_site_that_keeps_failing_is_left_alone_for_a_while(
    downloads, site, monkeypatch, log
):
    for number in range(5):
        _put_files(downloads / f"Show {number}", 1, 1)
        db.set_missing_link(f"0||Show {number}", f"{SERIES}-{number}")

    def down(url):
        site.fetched.append(url)
        raise RuntimeError("aniworld.to answered HTTP 503")

    monkeypatch.setattr(
        missing,
        "resolve_provider",
        lambda url: SimpleNamespace(name="AniWorld", series_cls=down),
    )
    missing.request_scan()

    assert len(site.fetched) == missing.SITE_FAILURE_LIMIT
    assert len(missing._schedule.retries) == 5
    assert any("keeps failing" in line for line in log)


def test_requests_to_one_site_are_spaced(monkeypatch):
    monkeypatch.setattr(missing, "REQUEST_PAUSE", 0.2)
    pacer = missing._Pacer()
    started = time.monotonic()
    for _ in range(3):
        pacer.wait()
    assert time.monotonic() - started >= 0.3


def test_each_site_has_its_own_line(downloads, monkeypatch):
    sto = "https://s.to/serie/example"
    jobs = [
        (missing.SeriesCopy(downloads / "A", None, None, "Default"), SERIES, None),
        (missing.SeriesCopy(downloads / "B", None, None, "Default"), sto, None),
    ]
    names = {SERIES: "AniWorld", sto: "SerienStream"}
    monkeypatch.setattr(
        missing, "resolve_provider", lambda url: SimpleNamespace(name=names[url])
    )
    with missing._scan.lock:
        missing._add_jobs(jobs)
    assert {site: len(jobs) for site, jobs in missing._scan.pending.items()} == {
        "AniWorld": 1,
        "SerienStream": 1,
    }


def test_a_folder_without_a_link_is_linked_by_its_file_tags(
    downloads, site, monkeypatch
):
    _put_files(downloads / FOLDER, 1, 1)
    monkeypatch.setattr(
        missing, "_link_from_file", lambda copy: missing.site_series_url(SERIES)
    )
    missing.request_scan()
    assert db.missing_links() == {f"0||{FOLDER}": SERIES}
    assert site.fetched == [SERIES]


def test_the_file_tag_names_the_series(downloads, monkeypatch):
    from aniworld.models.common import numbering

    _put_files(downloads / FOLDER, 1, 1)
    copy = missing.SeriesCopy(downloads / FOLDER, None, None, "Default")
    monkeypatch.setattr(
        numbering, "episode_url_from_file", lambda path: f"{SERIES}/staffel-1/episode-1"
    )
    assert LINK_FROM_FILE(copy) == SERIES
    monkeypatch.setattr(numbering, "episode_url_from_file", lambda path: None)
    assert LINK_FROM_FILE(copy) is None


def test_a_folder_that_a_download_is_filling_waits_for_it(library, site):
    missing.request_scan()
    _put_files(library, 1, 3)
    later = time.time() + 5
    os.utime(library / "Season 01", (later, later))
    db.add_to_queue(
        title="Example",
        series_url=f"{SERIES}/staffel-1",
        episodes=[f"{SERIES}/staffel-1/episode-4"],
        language="German Dub",
        provider="VOE",
    )
    missing.request_scan()
    assert site.fetched == [SERIES]


@pytest.mark.parametrize(
    "path", ["/api/missing/scan", "/api/missing/queue", "/api/missing/link"]
)
def test_a_body_that_is_not_an_object_is_refused_cleanly(client, enabled, path):
    assert client.post(path, json=["x"]).status_code < 500


def test_a_language_that_is_not_text_is_refused(client, enabled):
    response = client.post("/api/missing/queue", json={"key": "k", "language": ["x"]})
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# Only elsewhere: more episodes out by Jellyfin's data than the sites offer
# ---------------------------------------------------------------------------
@pytest.fixture
def aired(monkeypatch):
    from aniworld.web import jellyfin

    known = {}
    monkeypatch.setattr(jellyfin, "aired_episodes", lambda: dict(known))
    return known


def test_series_the_sites_lack_in_german_show_only_elsewhere(
    library, site, downloads, aired
):
    _put_files(downloads / "Lonely (2019)", 1, 1, 2)
    # Counted, not matched: three seasons on disk for one long TMDB season
    _put_files(downloads / "Long (2016)", 1, 1, 2)
    _put_files(downloads / "Long (2016)", 2, 1, 2)
    aired.update(
        {
            FOLDER: {"title": "Example", "aired": 20},
            "Lonely (2019)": {"title": "Lonely", "aired": 5},
            "Long (2016)": {"title": "Long", "aired": 4},
        }
    )
    missing.request_scan()
    rows = missing.overview()["elsewhere"]

    # Example is offered in German on AniWorld, so it stays in its own tab
    assert [row["title"] for row in rows] == ["Lonely"]
    assert rows[0]["missing"] == 3
    assert (rows[0]["on_disk"], rows[0]["aired"]) == (2, 5)
    assert rows[0]["series_url"] == ""


def test_a_series_out_only_in_english_on_the_site_shows_elsewhere(library, site, aired):
    site.catalogue[SERIES] = lambda: SimpleNamespace(
        title="Example",
        seasons=[
            _season(1, [(1, ["German Dub"]), (2, ["German Dub"]), (3, ["English Sub"])])
        ],
    )
    aired[FOLDER] = {"title": "Example", "aired": 3}
    missing.request_scan()
    row = missing.overview()["elsewhere"][0]
    assert row["series_url"] == SERIES
    assert row["other_languages"] == ["English Sub"]


def test_nothing_shows_elsewhere_without_jellyfin(library, site):
    missing.request_scan()
    assert missing.overview()["elsewhere"] == []
