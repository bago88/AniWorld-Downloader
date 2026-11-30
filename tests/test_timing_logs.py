"""Timing lines a NAS script reads back to compare page load times."""

import re
from types import SimpleNamespace

import pytest

from aniworld.web import media
from aniworld.web.views import api_media

SEASON_LOAD = re.compile(r"^Season page load: (\d+) pages in \d+\.\d\d s$")
EPISODE_LIST = re.compile(r"^Episode list: (\d+) episodes in \d+\.\d\d s$")


def _season(number):
    return SimpleNamespace(
        url=f"https://example.test/show/staffel-{number}",
        season_number=number,
        episode_count=12,
        episodes=[],
    )


@pytest.fixture
def fake_site(monkeypatch):
    def provider(name):
        return SimpleNamespace(
            name=name,
            series_cls=lambda url: SimpleNamespace(
                seasons=[_season(1), _season(2), _season(3)]
            ),
            season_cls=lambda url, series: _season(1),
        )

    def use(name="Example"):
        monkeypatch.setattr(api_media, "resolve_provider", lambda url: provider(name))

    monkeypatch.setattr(media, "downloaded_episode_urls", lambda *args: set())
    return use


def _messages(caplog, pattern):
    return [m for m in (r.getMessage() for r in caplog.records) if pattern.match(m)]


def test_loading_the_seasons_logs_pages_and_time(client, fake_site, caplog):
    fake_site()
    with caplog.at_level("INFO", logger=api_media.logger.name):
        response = client.get("/api/seasons", query_string={"url": "https://x.test/a"})
    assert response.status_code == 200
    [message] = _messages(caplog, SEASON_LOAD)
    assert SEASON_LOAD.match(message).group(1) == "3"


def test_deferred_season_counts_load_no_pages(client, fake_site, caplog):
    fake_site("BurningSeries")
    with caplog.at_level("INFO", logger=api_media.logger.name):
        client.get("/api/seasons", query_string={"url": "https://x.test/a"})
    [message] = _messages(caplog, SEASON_LOAD)
    assert SEASON_LOAD.match(message).group(1) == "0"


def test_loading_a_season_logs_its_episode_count_and_time(client, fake_site, caplog):
    fake_site()
    with caplog.at_level("INFO", logger=api_media.logger.name):
        response = client.get("/api/episodes", query_string={"url": "https://x.test/a"})
    assert response.status_code == 200
    [message] = _messages(caplog, EPISODE_LIST)
    assert EPISODE_LIST.match(message).group(1) == "0"
