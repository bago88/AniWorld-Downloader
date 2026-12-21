"""Regression checks for configuration rendered into the Web UI."""

import json
import re

import pytest


def _site_config(client):
    response = client.get("/")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    config = re.search(
        r'<script id="site-config" type="application/json">(.*?)</script>',
        html,
        re.DOTALL,
    )
    assert config is not None
    return json.loads(config.group(1))


@pytest.mark.parametrize(
    ("site", "languages"),
    [
        ("aniworld", ["German Dub", "English Sub", "German Sub", "English Dub"]),
        ("sto", ["German Dub", "German Sub", "English Dub"]),
        ("megakino", ["German Dub"]),
    ],
)
def test_home_renders_site_languages(client, site, languages):
    settings = _site_config(client)
    assert settings["SITE_LANGUAGES"][site] == languages
    assert settings["DEFAULT_LANGUAGE"] == "German Dub"
    assert settings["AUTOSYNC_ENABLED"] is False
    assert "VOE" in settings["STATIC_PROVIDERS"]


def test_home_filters_languages_by_default(client):
    settings = _site_config(client)
    assert settings["SHOW_ALL_LANGUAGES"] is False
    assert settings["ENGLISH_SUB_DISABLED"] is False


def test_home_offers_every_language_when_asked(client, monkeypatch):
    monkeypatch.setenv("ANIWORLD_SHOW_ALL_LANGUAGES", "1")
    monkeypatch.setenv("ANIWORLD_DISABLE_ENGLISH_SUB", "1")
    settings = _site_config(client)
    assert settings["SHOW_ALL_LANGUAGES"] is True
    # The page still has to drop English Sub itself, the probe no longer does
    assert settings["ENGLISH_SUB_DISABLED"] is True


def test_download_widget_is_off_by_default(client):
    html = client.get("/").get_data(as_text=True)
    assert 'id="downloadWidget"' not in html
    assert "download-widget.js" not in html


@pytest.mark.parametrize("page", ["/", "/library", "/settings"])
def test_download_widget_is_on_every_page_when_enabled(client, monkeypatch, page):
    monkeypatch.setenv("ANIWORLD_DOWNLOAD_WIDGET", "1")
    html = client.get(page).get_data(as_text=True)
    assert 'id="downloadWidget"' in html
    # queue-badge.js looks for the widget as it starts, so it has to load first
    assert html.index("download-widget.js") < html.index("queue-badge.js")


def test_download_widget_stays_off_the_queue_page(client, monkeypatch):
    monkeypatch.setenv("ANIWORLD_DOWNLOAD_WIDGET", "1")
    html = client.get("/queue").get_data(as_text=True)
    assert 'id="downloadWidget"' not in html
    assert "download-widget.js" not in html


def test_download_widget_toggle_survives_the_settings_api(client):
    assert (
        client.put("/api/settings", json={"download_widget": True}).status_code == 200
    )
    assert client.get("/api/settings").get_json()["download_widget"] is True
    assert 'id="downloadWidget"' in client.get("/").get_data(as_text=True)
    exported = client.get("/api/settings/env").get_data(as_text=True)
    assert "ANIWORLD_DOWNLOAD_WIDGET=1" in exported

    client.put("/api/settings", json={"download_widget": False})
    assert 'id="downloadWidget"' not in client.get("/").get_data(as_text=True)


# ---------------------------------------------------------------------------
# Queue title links: /?series=<url> opens that series on the home page
# ---------------------------------------------------------------------------
ANIWORLD_SERIES = "https://aniworld.to/anime/stream/naruto"


class _LogRecorder:
    def __init__(self):
        self.lines = []

    def info(self, message, *args):
        self.lines.append(("INFO", message % args))

    def warning(self, message, *args):
        self.lines.append(("WARNING", message % args))


@pytest.fixture
def series_link_log(monkeypatch):
    from aniworld.web.views import pages

    recorder = _LogRecorder()
    monkeypatch.setattr(pages, "logger", recorder)
    return recorder.lines


def _link_base(html):
    found = re.search(r"window\.SERIES_LINK_BASE = (.*?);", html)
    assert found is not None
    return json.loads(found.group(1))


def test_queue_title_links_are_off_by_default(client, series_link_log):
    assert _link_base(client.get("/queue").get_data(as_text=True)) is None
    response = client.get(f"/?series={ANIWORLD_SERIES}")
    config = _site_config(client)
    assert response.status_code == 200
    assert config["LINKED_SERIES"] is None
    assert series_link_log == []


@pytest.mark.parametrize("page", ["/queue", "/library", "/settings"])
def test_queue_title_links_are_exposed_when_enabled(client, monkeypatch, page):
    monkeypatch.setenv("ANIWORLD_QUEUE_TITLE_LINK", "1")
    assert _link_base(client.get(page).get_data(as_text=True)) == "/"


def test_series_link_opens_the_series(client, monkeypatch, series_link_log):
    monkeypatch.setenv("ANIWORLD_QUEUE_TITLE_LINK", "1")
    html = client.get("/", query_string={"series": ANIWORLD_SERIES + "/"}).get_data(
        as_text=True
    )
    config = re.search(
        r'<script id="site-config" type="application/json">(.*?)</script>',
        html,
        re.DOTALL,
    )
    linked = json.loads(config.group(1))["LINKED_SERIES"]
    assert linked == {"url": ANIWORLD_SERIES, "site": "aniworld"}
    assert series_link_log == [
        ("INFO", f"Series opened from queue link: {ANIWORLD_SERIES}")
    ]


@pytest.mark.parametrize(
    ("url", "site"),
    [
        ("https://aniworld.to/anime/stream/naruto", "aniworld"),
        ("https://s.to/serie/breaking-bad", "sto"),
        ("https://filmpalast.to/stream/inception", "filmpalast"),
        ("https://mangafire.to/title/onepiece", "mangafire"),
        ("https://moflix-stream.xyz/titles/123/some-title", "moflix"),
    ],
)
def test_series_link_target_knows_the_supported_sites(url, site, monkeypatch):
    from aniworld.web.settings_store import site_env_key
    from aniworld.web.views.pages import series_link_target

    # Moflix starts switched off, so turn on whichever site is under test.
    monkeypatch.setenv(site_env_key(site), "1")
    assert series_link_target(url)["site"] == site


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("", "empty URL"),
        ("https://evil.example/anime/stream/naruto", "unsupported site"),
        ("javascript:alert(1)", "not an http(s) URL"),
        ("//aniworld.to/anime/stream/naruto", "not an http(s) URL"),
        ("https://aniworld.to@evil.example/anime/stream/x", "credentials"),
        ("https://aniworld.to/anime/stream/naruto\nINFO fake", "control"),
        ("https://aniworld.to/anime/stream/" + "a" * 3000, "too long"),
        ("https://hanime.tv/videos/hentai/some-title", "switched off"),
    ],
)
def test_series_link_rejects_what_it_cannot_open(
    client, monkeypatch, series_link_log, url, reason
):
    monkeypatch.setenv("ANIWORLD_QUEUE_TITLE_LINK", "1")
    response = client.get("/", query_string={"series": url})
    assert response.status_code == 200
    assert "evil.example" not in response.get_data(as_text=True)
    assert _site_config(client)["LINKED_SERIES"] is None
    assert len(series_link_log) == 1
    level, line = series_link_log[0]
    assert level == "WARNING"
    assert reason in line


def test_queue_title_link_toggle_survives_the_settings_api(client):
    assert (
        client.put("/api/settings", json={"queue_title_link": True}).status_code == 200
    )
    assert client.get("/api/settings").get_json()["queue_title_link"] is True
    assert _link_base(client.get("/queue").get_data(as_text=True)) == "/"
    exported = client.get("/api/settings/env").get_data(as_text=True)
    assert "ANIWORLD_QUEUE_TITLE_LINK=1" in exported

    client.put("/api/settings", json={"queue_title_link": False})
    assert _link_base(client.get("/queue").get_data(as_text=True)) is None


def test_queue_move_end_buttons_are_off_by_default(client):
    assert "data-move-ends" not in client.get("/queue").get_data(as_text=True)


def test_queue_move_end_toggle_survives_the_settings_api(client):
    assert (
        client.put("/api/settings", json={"queue_move_ends": True}).status_code == 200
    )
    assert client.get("/api/settings").get_json()["queue_move_ends"] is True
    assert 'data-move-ends="1"' in client.get("/queue").get_data(as_text=True)
    exported = client.get("/api/settings/env").get_data(as_text=True)
    assert "ANIWORLD_QUEUE_MOVE_ENDS=1" in exported

    client.put("/api/settings", json={"queue_move_ends": False})
    assert "data-move-ends" not in client.get("/queue").get_data(as_text=True)
