"""Telling Jellyfin about finished folders, and reading watched progress from it.

No request is sent for real. niquests.request is replaced by a recorder that
answers each path with whatever the test asks for, and the background thread
runs the request right away.
"""

import logging

import niquests
import pytest
from dotenv import dotenv_values

from aniworld.web import db, jellyfin, settings_store, worker

URL = "http://jellyfin:8096"
KEY = "jellyfin-secret-key"
PATH_MAP = (
    "/anime-library=/Daten/Serien/Anime|/serien-library=/Daten/Serien/Normal"
    "|/filme-library=/Daten/Filme"
)


class FakeResponse:
    def __init__(self, status_code=200, payload=None, reason="OK"):
        self.status_code = status_code
        self.reason = reason
        self.payload = payload

    def json(self):
        return self.payload


class Server(list):
    """The requests made so far. `answers` maps a path prefix to its reply."""

    def __init__(self):
        super().__init__()
        self.answers = {}

    def reply(self, method, url, **kwargs):
        self.append({"method": method, "url": url, **kwargs})
        path = url[len(URL) :]
        for prefix, answer in self.answers.items():
            if path.startswith(prefix):
                if isinstance(answer, Exception):
                    raise answer
                return answer
        return FakeResponse(204, reason="No Content")


@pytest.fixture(autouse=True)
def fresh_cache():
    jellyfin.forget_cache()
    yield
    jellyfin.forget_cache()


@pytest.fixture
def server(monkeypatch):
    fake = Server()
    monkeypatch.setattr(jellyfin.niquests, "request", fake.reply)
    monkeypatch.setattr(jellyfin, "_in_background", lambda target, *args: target(*args))
    return fake


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("ANIWORLD_JELLYFIN", "1")
    monkeypatch.setenv("ANIWORLD_JELLYFIN_URL", URL)
    monkeypatch.setenv("ANIWORLD_JELLYFIN_API_KEY", KEY)
    monkeypatch.setenv("ANIWORLD_JELLYFIN_USER", "Bago")
    monkeypatch.setenv("ANIWORLD_JELLYFIN_PATH_MAP", PATH_MAP)


@pytest.fixture
def log(monkeypatch, caplog):
    """The app logger does not propagate, so swap in one caplog can see."""
    monkeypatch.setattr(jellyfin, "logger", logging.getLogger("test_jellyfin"))
    caplog.set_level(logging.INFO, logger="test_jellyfin")
    return caplog


# ---------------------------------------------------------------------------
# Path mapping
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "container, seen_by_jellyfin",
    [
        ("/anime-library/One Piece (1999)", "/Daten/Serien/Anime/One Piece (1999)"),
        ("/filme-library/Heat (1995)", "/Daten/Filme/Heat (1995)"),
        ("/anime-library", "/Daten/Serien/Anime"),
        ("/anime-library-old/Naruto", "/anime-library-old/Naruto"),
        ("/somewhere/else", "/somewhere/else"),
    ],
)
def test_container_paths_are_translated(configured, container, seen_by_jellyfin):
    assert jellyfin.to_jellyfin_path(container) == seen_by_jellyfin


def test_jellyfin_paths_translate_back(configured):
    assert (
        jellyfin.from_jellyfin_path("/Daten/Serien/Normal/Dark (2017)")
        == "/serien-library/Dark (2017)"
    )


def test_the_longest_matching_prefix_wins(monkeypatch):
    monkeypatch.setenv(
        "ANIWORLD_JELLYFIN_PATH_MAP", "/media=/a | /media/anime=/b/anime/ "
    )
    assert jellyfin.to_jellyfin_path("/media/anime/X") == "/b/anime/X"
    assert jellyfin.to_jellyfin_path("/media/films/Y") == "/a/films/Y"


def test_without_a_mapping_paths_are_sent_unchanged():
    assert jellyfin.to_jellyfin_path("/anime-library/X") == "/anime-library/X"


def test_a_broken_mapping_is_refused_only_when_strict():
    with pytest.raises(jellyfin.JellyfinError):
        jellyfin.parse_path_map("/a=/b|nonsense", strict=True)
    assert jellyfin.parse_path_map("/a=/b|nonsense") == [("/a", "/b")]


# ---------------------------------------------------------------------------
# Finished folders
# ---------------------------------------------------------------------------
def test_nothing_is_sent_while_switched_off(server, configured, monkeypatch):
    monkeypatch.setenv("ANIWORLD_JELLYFIN", "0")
    jellyfin.folders_finished(["/anime-library/One Piece"])
    assert server == []


def test_a_finished_folder_is_sent_as_jellyfin_sees_it(server, configured):
    jellyfin.folders_finished(["/anime-library/One Piece (1999)"])

    (request,) = server
    assert request["method"] == "POST"
    assert request["url"] == f"{URL}/Library/Media/Updated"
    assert request["headers"]["Authorization"] == f'MediaBrowser Token="{KEY}"'
    assert request["json"] == {
        "Updates": [
            {"Path": "/Daten/Serien/Anime/One Piece (1999)", "UpdateType": "Modified"}
        ]
    }
    assert request["timeout"] == jellyfin.TIMEOUT_SECONDS


def test_several_folders_go_in_one_request(server, configured):
    jellyfin.folders_finished(["/filme-library/Heat", "/anime-library/X", ""])
    (request,) = server
    assert [u["Path"] for u in request["json"]["Updates"]] == [
        "/Daten/Serien/Anime/X",
        "/Daten/Filme/Heat",
    ]


def test_no_folders_send_nothing(server, configured):
    jellyfin.folders_finished([])
    assert server == []


def test_a_missing_key_is_logged_not_raised(server, configured, monkeypatch, log):
    monkeypatch.delenv("ANIWORLD_JELLYFIN_API_KEY")
    jellyfin.folders_finished(["/anime-library/X"])
    assert server == []
    assert "No Jellyfin API key is set" in log.text


@pytest.mark.parametrize(
    "answer",
    [
        niquests.exceptions.ConnectionError(f"refused, token {KEY}"),
        FakeResponse(401, reason="Unauthorized"),
    ],
)
def test_a_failure_is_logged_and_swallowed(server, configured, log, answer):
    server.answers["/Library/Media/Updated"] = answer
    jellyfin.folders_finished(["/anime-library/X"])

    warnings = [r for r in log.records if r.levelno == logging.WARNING]
    assert warnings, "the failure shows up in the log"
    assert "/Daten/Serien/Anime/X" in log.text
    assert KEY not in log.text


def test_the_request_runs_off_the_calling_thread(configured, monkeypatch):
    started = []
    monkeypatch.setattr(
        jellyfin.threading,
        "Thread",
        lambda **kwargs: started.append(kwargs) or type("T", (), {"start": id})(),
    )
    jellyfin.folders_finished(["/anime-library/X"])
    assert started[0]["target"] is jellyfin.send_folder_updates
    assert started[0]["daemon"] is True


# ---------------------------------------------------------------------------
# The worker hook
# ---------------------------------------------------------------------------
class FolderEpisode:
    def __init__(self, url, folder, error=None):
        self.url = url
        self._base_folder = folder
        self.error = error

    def download(self):
        if self.error:
            raise self.error


class FakeProvider:
    name = "VOE"


@pytest.fixture
def told(monkeypatch):
    calls = []
    monkeypatch.setattr(
        worker.jellyfin, "folders_finished", lambda folders: calls.append(set(folders))
    )
    monkeypatch.setattr(worker, "_notify_discord", lambda item, failed=0: None)
    return calls


def run_item(monkeypatch, queue_item, folder_of, fails=()):
    def build(url, extra, item, selected_path, shared=None):
        error = RuntimeError("boom") if url in fails else None
        return FakeProvider(), FolderEpisode(url, folder_of(url), error)

    monkeypatch.setattr(worker, "_build_episode", build)
    queue_id = queue_item(episodes=["https://x/ep1", "https://x/ep2"])
    db.set_queue_status(queue_id, "running")
    return worker._process(db.get_queue_item(queue_id))


def test_a_completed_item_reports_its_folder(monkeypatch, queue_item, told):
    monkeypatch.setenv("ANIWORLD_JELLYFIN", "1")
    status = run_item(monkeypatch, queue_item, lambda url: "/anime-library/One Piece")
    assert status == "completed"
    assert told == [{"/anime-library/One Piece"}]


def test_a_partly_failed_item_reports_the_folder_it_wrote(
    monkeypatch, queue_item, told
):
    monkeypatch.setenv("ANIWORLD_JELLYFIN", "1")
    status = run_item(
        monkeypatch,
        queue_item,
        lambda url: f"/anime-library/{url[-3:]}",
        fails={"https://x/ep2"},
    )
    assert status == "completed"
    assert told == [{"/anime-library/ep1"}]


def test_a_failed_item_reports_nothing(monkeypatch, queue_item, told):
    monkeypatch.setenv("ANIWORLD_JELLYFIN", "1")
    status = run_item(
        monkeypatch,
        queue_item,
        lambda url: "/anime-library/X",
        fails={"https://x/ep1", "https://x/ep2"},
    )
    assert status == "failed"
    assert told == []


def test_switched_off_the_folder_is_not_even_looked_up(monkeypatch, queue_item, told):
    class Untouchable:
        def download(self):
            pass

        @property
        def _base_folder(self):
            raise AssertionError("looked up while Jellyfin is off")

    monkeypatch.setattr(
        worker,
        "_build_episode",
        lambda *args, **kwargs: (FakeProvider(), Untouchable()),
    )
    queue_id = queue_item(episodes=["https://x/ep1"])
    db.set_queue_status(queue_id, "running")
    assert worker._process(db.get_queue_item(queue_id)) == "completed"
    assert told == [set()]


def test_parallel_jobs_report_their_folder_too(monkeypatch, queue_item, told):
    monkeypatch.setenv("ANIWORLD_JELLYFIN", "1")
    queue_id = queue_item(episodes=["https://x/ep1"])
    db.set_queue_status(queue_id, "running")
    job = worker._Job(db.get_queue_item(queue_id))
    worker._remember_folder(job.shared, FolderEpisode("u", "/filme-library/Heat"))
    job.done = 1
    job.started = 1
    assert job.finish() == "completed"
    assert told == [{"/filme-library/Heat"}]


# ---------------------------------------------------------------------------
# Watched progress
# ---------------------------------------------------------------------------
USERS = FakeResponse(
    payload=[{"Name": "admin", "Id": "a1"}, {"Name": "bago", "Id": "u7"}]
)
ITEMS = FakeResponse(
    payload={
        "Items": [
            {
                "Type": "Series",
                "Path": "/Daten/Serien/Anime/One Piece (1999)",
                "UserData": {"PlayedPercentage": 25.0, "Played": False},
            },
            {
                "Type": "Series",
                "Path": "/Daten/Serien/Normal/Dark (2017)",
                "UserData": {"Played": True},
            },
            {
                "Type": "Series",
                "Path": "/Daten/Serien/Anime/Naruto",
                "RecursiveItemCount": 10,
                "UserData": {"UnplayedItemCount": 4},
            },
            {
                "Type": "Series",
                "Path": "/Daten/Serien/Anime/Untouched",
                "UserData": {},
            },
            {
                "Type": "Movie",
                "Path": "/Daten/Filme/Heat (1995)/Heat (1995).mkv",
                "UserData": {"Played": True},
            },
            {
                "Type": "Movie",
                "Path": "/Daten/Filme/Alien (1979)/Alien (1979).mkv",
                "UserData": {"Played": False, "PlayedPercentage": 40},
            },
        ]
    }
)


@pytest.fixture
def library(server):
    server.answers["/Users/u7/Items"] = ITEMS
    server.answers["/Users"] = USERS
    return server


def test_progress_is_keyed_by_folder_name(library, configured):
    assert jellyfin.series_progress() == {
        "One Piece (1999)": 0.25,
        "Dark (2017)": 1.0,
        "Naruto": 0.6,
        "Untouched": 0.0,
        "Heat (1995)": 1.0,
        "Alien (1979)": 0.0,
    }
    items = library[-1]
    assert items["method"] == "GET"
    assert items["url"].startswith(f"{URL}/Users/u7/Items?")
    for part in (
        "IncludeItemTypes=Series,Movie",
        "Recursive=true",
        "EnableUserData=true",
    ):
        assert part in items["url"]
    assert items["headers"]["Authorization"] == f'MediaBrowser Token="{KEY}"'


def test_progress_is_cached(library, configured):
    first = jellyfin.series_progress()
    jellyfin.series_progress()
    assert len(library) == 2, "one users lookup and one items request"
    assert jellyfin.series_progress() == first


def test_the_cache_runs_out(library, configured, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(jellyfin.time, "monotonic", lambda: clock[0])
    jellyfin.series_progress()
    clock[0] += jellyfin.PROGRESS_SECONDS + 1
    jellyfin.series_progress()
    items_requests = [r for r in library if "/Items" in r["url"]]
    assert len(items_requests) == 2
    assert len(library) == 3, "the user id is still known"


@pytest.mark.parametrize(
    "missing",
    [
        "ANIWORLD_JELLYFIN",
        "ANIWORLD_JELLYFIN_URL",
        "ANIWORLD_JELLYFIN_API_KEY",
        "ANIWORLD_JELLYFIN_USER",
    ],
)
def test_progress_is_empty_when_not_configured(
    library, configured, monkeypatch, missing
):
    monkeypatch.delenv(missing)
    assert jellyfin.series_progress() == {}
    assert library == []


def test_progress_is_empty_when_unreachable(server, configured, log):
    server.answers["/Users"] = niquests.exceptions.ConnectionError("refused")
    assert jellyfin.series_progress() == {}
    assert "watched progress" in log.text


def test_an_unknown_user_gives_no_progress(server, configured, monkeypatch):
    server.answers["/Users"] = USERS
    monkeypatch.setenv("ANIWORLD_JELLYFIN_USER", "nobody")
    assert jellyfin.series_progress() == {}


# ---------------------------------------------------------------------------
# Connection test
# ---------------------------------------------------------------------------
def test_the_connection_test_reports_server_and_version(server, configured, client):
    server.answers["/System/Info"] = FakeResponse(
        payload={"ServerName": "nas", "Version": "10.10.7"}
    )
    body = client.post("/api/jellyfin/test").get_json()
    assert body == {"ok": True, "server": "nas", "version": "10.10.7"}
    assert server[0]["url"] == f"{URL}/System/Info"


def test_the_connection_test_reports_errors(server, configured, client):
    server.answers["/System/Info"] = niquests.exceptions.ConnectionError(
        f"refused {KEY}"
    )
    body = client.post("/api/jellyfin/test").get_json()
    assert body["ok"] is False
    assert body["error"] == f"Could not connect to {URL}"
    assert KEY not in str(body)


def test_the_connection_test_reports_a_rejected_key(server, configured, client):
    server.answers["/System/Info"] = FakeResponse(401, reason="Unauthorized")
    body = client.post("/api/jellyfin/test").get_json()
    assert body == {"ok": False, "error": "Jellyfin answered 401 Unauthorized"}


def test_the_connection_test_without_a_url(server, client):
    body = client.post("/api/jellyfin/test").get_json()
    assert body == {"ok": False, "error": "No Jellyfin URL is set"}
    assert server == []


def test_the_connection_test_is_admin_only(auth_client):
    from aniworld.web.views import ADMIN_ENDPOINTS

    assert "api.check_jellyfin_connection" in ADMIN_ENDPOINTS
    db.create_user("root", "hunter2hunter2", role="admin")
    db.create_user("bob", "hunter2hunter2")
    auth_client.post("/login", data={"username": "bob", "password": "hunter2hunter2"})
    assert auth_client.post("/api/jellyfin/test").status_code == 403


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
@pytest.fixture
def env_file(monkeypatch, tmp_path):
    monkeypatch.setattr(settings_store, "ANIWORLD_CONFIG_DIR", tmp_path)
    return tmp_path / ".env"


def test_jellyfin_is_off_by_default(client):
    data = client.get("/api/settings").get_json()
    assert data["jellyfin"] is False
    assert data["jellyfin_server"] == {
        "url": "",
        "api_key_set": False,
        "user": "",
        "path_map": "",
    }


def test_the_settings_never_leak_the_api_key(client, configured):
    response = client.get("/api/settings")
    server = response.get_json()["jellyfin_server"]
    assert server["api_key_set"] is True
    assert "api_key" not in server
    assert KEY not in response.get_data(as_text=True)


def test_the_flag_is_a_plain_toggle(client):
    client.put("/api/settings", json={"jellyfin": True})
    assert jellyfin.enabled()


def test_saving_applies_at_once_and_survives_a_restart(client, env_file):
    response = client.put(
        "/api/settings",
        json={
            "jellyfin_server": {
                "url": f"{URL}/",
                "api_key": KEY,
                "user": "Bago",
                "path_map": PATH_MAP,
            }
        },
    )
    assert response.status_code == 200
    assert jellyfin.server_url() == URL
    assert jellyfin.api_key() == KEY

    loaded = dotenv_values(env_file)
    assert loaded["ANIWORLD_JELLYFIN_URL"] == URL
    assert loaded["ANIWORLD_JELLYFIN_API_KEY"] == KEY
    assert loaded["ANIWORLD_JELLYFIN_USER"] == "Bago"
    assert loaded["ANIWORLD_JELLYFIN_PATH_MAP"] == PATH_MAP


def test_the_placeholder_keeps_the_saved_key(client, env_file):
    client.put("/api/settings", json={"jellyfin_server": {"api_key": KEY}})
    client.put(
        "/api/settings",
        json={"jellyfin_server": {"api_key": settings_store.SECRET_PLACEHOLDER}},
    )
    assert jellyfin.api_key() == KEY
    assert dotenv_values(env_file)["ANIWORLD_JELLYFIN_API_KEY"] == KEY


@pytest.mark.parametrize(
    "fields, reason",
    [
        ({"url": "jellyfin:8096"}, "http:// or https://"),
        ({"path_map": "/a=/b|broken"}, "path mapping"),
        ({"user": "a\nb"}, "one line"),
        ({"api_key": "${HOME}"}, "variable"),
    ],
)
def test_broken_settings_are_refused(client, env_file, fields, reason):
    response = client.put("/api/settings", json={"jellyfin_server": fields})
    assert response.status_code == 400
    assert reason in response.get_json()["error"]
    assert not env_file.exists()


def test_the_export_has_the_settings_but_not_the_key(client, configured):
    body = client.get("/api/settings/env").get_data(as_text=True)
    loaded = {
        line.partition("=")[0]: line.partition("=")[2]
        for line in body.splitlines()
        if line and not line.startswith("#")
    }
    assert loaded["ANIWORLD_JELLYFIN"] == "1"
    assert loaded["ANIWORLD_JELLYFIN_URL"] == URL
    assert loaded["ANIWORLD_JELLYFIN_USER"] == "Bago"
    assert "ANIWORLD_JELLYFIN_PATH_MAP" in loaded
    assert "ANIWORLD_JELLYFIN_API_KEY" not in loaded
    assert KEY not in body


def test_the_env_template_lists_every_key():
    from pathlib import Path

    example = Path(settings_store.__file__).parents[1] / ".env.example"
    keys = dotenv_values(example)
    for key in (
        "ANIWORLD_JELLYFIN",
        "ANIWORLD_JELLYFIN_URL",
        "ANIWORLD_JELLYFIN_API_KEY",
        "ANIWORLD_JELLYFIN_USER",
        "ANIWORLD_JELLYFIN_PATH_MAP",
    ):
        assert key in keys
    assert keys["ANIWORLD_JELLYFIN"] == "0"


# ---------------------------------------------------------------------------
# Movies with their genres, for the movie recommendations
# ---------------------------------------------------------------------------
MOVIES = FakeResponse(
    payload={
        "Items": [
            {
                "Name": "Heat",
                "Type": "Movie",
                "Genres": ["Action", "Krimi"],
                "UserData": {"Played": True},
            },
            {"Name": "Alien", "Type": "Movie", "Genres": ["Horror"], "UserData": {}},
            {"Name": "", "Type": "Movie", "Genres": ["Drama"]},
        ]
    }
)


def test_library_movies_list_genres_and_what_was_watched(server, configured):
    # The first matching prefix answers, so the longer one goes first
    server.answers["/Users/u7/Items"] = MOVIES
    server.answers["/Users"] = USERS
    assert jellyfin.library_movies() == [
        {"title": "Heat", "genres": ["Action", "Krimi"], "watched": 1.0},
        {"title": "Alien", "genres": ["Horror"], "watched": 0.0},
    ]
    request = server[-1]
    assert "IncludeItemTypes=Movie&" in request["url"]
    assert "Fields=Path,Genres" in request["url"]
    jellyfin.library_movies()
    assert len([r for r in server if "/Items" in r["url"]]) == 1, "cached"


def test_library_movies_are_empty_while_jellyfin_is_off(server, monkeypatch):
    monkeypatch.delenv("ANIWORLD_JELLYFIN", raising=False)
    assert jellyfin.library_movies() == []
    assert len(server) == 0


# ---------------------------------------------------------------------------
# Episodes out per series, for the "only elsewhere" list
# ---------------------------------------------------------------------------
class EpisodeServer(Server):
    def reply(self, method, url, **kwargs):
        self.append({"method": method, "url": url, **kwargs})
        if "/Users?" in url or url.endswith("/Users"):
            return USERS
        if "Ids=" in url:
            return FakeResponse(
                payload={
                    "Items": [
                        {
                            "Id": "s1",
                            "Name": "Heat Show",
                            "Path": "/Daten/Serien/Anime/Heat Show (2020)",
                        }
                    ]
                }
            )
        if "IsMissing=false" in url:
            assert "ParentId=s1" in url, "only series with missing episodes"
            return FakeResponse(
                payload={
                    "Items": [
                        {"SeriesId": "s1", "ParentIndexNumber": 1},
                        {"SeriesId": "s1", "ParentIndexNumber": 1},
                        {"SeriesId": "s1", "ParentIndexNumber": 0},
                    ]
                }
            )
        return FakeResponse(
            payload={
                "Items": [
                    {
                        "SeriesId": "s1",
                        "ParentIndexNumber": 1,
                        "PremiereDate": "2020-01-01T00:00:00Z",
                    },
                    # Out only days ago: the sites are a little behind
                    {
                        "SeriesId": "s1",
                        "ParentIndexNumber": 1,
                        "PremiereDate": "2999-01-01T00:00:00Z",
                    },
                ]
            }
        )


def test_aired_episodes_count_regular_episodes_out_long_enough(configured, monkeypatch):
    fake = EpisodeServer()
    monkeypatch.setattr(jellyfin.niquests, "request", fake.reply)
    assert jellyfin.aired_episodes() == {
        "Heat Show (2020)": {"title": "Heat Show", "aired": 3}
    }
    jellyfin.aired_episodes()
    assert len([r for r in fake if "Episode" in r["url"]]) == 2, "cached"


def test_without_missing_episodes_nothing_else_is_asked(configured, monkeypatch):
    fake = EpisodeServer()
    monkeypatch.setattr(jellyfin.niquests, "request", fake.reply)
    monkeypatch.setattr(jellyfin, "_regular_episodes", lambda user_id, query: [])
    assert jellyfin.aired_episodes() == {}
    assert not [r for r in fake if "Ids=" in r["url"]]


def test_aired_episodes_are_empty_while_jellyfin_is_off(server, monkeypatch):
    monkeypatch.delenv("ANIWORLD_JELLYFIN", raising=False)
    assert jellyfin.aired_episodes() == {}
    assert len(server) == 0


TITLES = FakeResponse(
    payload={
        "Items": [
            {"Name": "Overgeared", "OriginalTitle": "Tempal", "Type": "Series"},
            {"Name": "Heat", "OriginalTitle": "Heat", "Type": "Movie"},
            {"Name": "", "Type": "Movie"},
        ]
    }
)


def test_library_titles_hold_names_and_original_titles(server, configured):
    server.answers["/Users/u7/Items"] = TITLES
    server.answers["/Users"] = USERS
    assert jellyfin.library_titles() == ["Heat", "Overgeared", "Tempal"]
    assert "IncludeItemTypes=Movie,Series&" in server[-1]["url"]
    jellyfin.library_titles()
    assert len([r for r in server if "/Items" in r["url"]]) == 1, "cached"


def test_library_titles_are_empty_while_jellyfin_is_off(server, monkeypatch):
    monkeypatch.setenv("ANIWORLD_JELLYFIN", "0")
    assert jellyfin.library_titles() == []
