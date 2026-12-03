"""Regressions for provider failures and preview URL construction."""

import contextlib
import re
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from aniworld.autodeps import ChromiumDependencyError
from aniworld.extractors.common import ProviderBlocked, ProviderUnavailable
from aniworld.extractors.provider import voe
from aniworld.models import AniworldEpisode
from aniworld.models.common import common
from aniworld.models.s_to import episode as sto
from aniworld.playwright import captcha


@pytest.fixture
def voe_preview_session(monkeypatch):
    session = SimpleNamespace(
        get=Mock(return_value=SimpleNamespace(text="", raise_for_status=Mock())),
        head=Mock(
            return_value=SimpleNamespace(
                headers={"Content-Type": "image/jpeg"}, raise_for_status=Mock()
            )
        ),
    )
    monkeypatch.setattr(voe, "GLOBAL_SESSION", session)
    return session


@pytest.mark.parametrize("quote", ["'", '"'])
@pytest.mark.parametrize("padding", ["", " \n\t"])
def test_voe_preview_requests_the_unquoted_url(voe_preview_session, quote, padding):
    session = voe_preview_session
    session.get.return_value.text = (
        f"window.location = {quote}{padding}https://mirror.example/e/abc{quote};"
    )
    headers = {"Referer": "https://voe.sx/"}
    expected = "https://mirror.example/cache/abc_storyboard_L2.jpg"

    result = voe.get_preview_image_link_from_voe(
        "https://voe.sx/e/start", headers=headers
    )

    assert result == expected
    session.get.assert_called_once_with("https://voe.sx/e/start", headers=headers)
    session.head.assert_called_once_with(
        expected, headers=headers, allow_redirects=True
    )
    session.get.return_value.raise_for_status.assert_called_once()
    session.head.return_value.raise_for_status.assert_called_once()


def test_voe_preview_without_a_redirect_does_not_request_an_image(voe_preview_session):
    with pytest.raises(ValueError, match="No redirect URL found"):
        voe.get_preview_image_link_from_voe("https://voe.sx/e/start")
    voe_preview_session.head.assert_not_called()


def test_voe_preview_rejects_a_non_image_response(voe_preview_session):
    voe_preview_session.get.return_value.text = (
        'window.location = "https://mirror.example/e/abc";'
    )
    voe_preview_session.head.return_value.headers = {"Content-Type": "text/html"}

    with pytest.raises(ValueError, match="Preview image not reachable"):
        voe.get_preview_image_link_from_voe("https://voe.sx/e/start")


@pytest.mark.parametrize("status", [404, 410])
@pytest.mark.parametrize("redirect", [False, True])
def test_deleted_voe_does_not_retry(monkeypatch, status, redirect):
    responses = [("deleted", "https://voe.sx/e/deleted", status)]
    if redirect:
        responses.insert(
            0,
            (
                'window.location="https://voe.sx/e/deleted"',
                "https://voe.sx/e/start",
                200,
            ),
        )
    fetch = Mock(side_effect=responses)
    sleep = Mock()
    monkeypatch.setattr(voe, "_voe_get", fetch)
    monkeypatch.setattr(voe.time, "sleep", sleep)
    with pytest.raises(ValueError, match=f"HTTP {status}"):
        voe.get_direct_link_from_voe("https://voe.sx/e/start")
    assert fetch.call_count == len(responses)
    sleep.assert_not_called()


def test_temporary_voe_failure_still_retries(monkeypatch):
    fetch = Mock(
        side_effect=[
            ("error", "https://voe.sx/e/start", 500),
            ("'hls': 'https://cdn.example/video.m3u8'", "https://voe.sx/e/start", 200),
        ]
    )
    sleep = Mock()
    monkeypatch.setattr(voe, "_voe_get", fetch)
    monkeypatch.setattr(voe.time, "sleep", sleep)
    assert (
        voe.get_direct_link_from_voe("https://voe.sx/e/start")
        == "https://cdn.example/video.m3u8"
    )
    sleep.assert_called_once_with(2)


BLOCKED = ("<html>403 Forbidden</html>", "https://voe.sx/e/start", 403)
VIDEO = ("'hls': 'https://cdn.example/video.m3u8'", "https://voe.sx/e/start", 200)


@pytest.fixture
def voe_static(monkeypatch):
    fetch = Mock()
    solve = Mock()
    sleep = Mock()
    monkeypatch.setattr(voe, "_voe_get", fetch)
    monkeypatch.setattr(voe, "solve_captcha_page", solve)
    monkeypatch.setattr(voe.time, "sleep", sleep)
    return SimpleNamespace(fetch=fetch, solve=solve, sleep=sleep)


def test_unsolved_voe_challenge_opens_the_browser_only_once(voe_static):
    voe_static.fetch.side_effect = [BLOCKED]
    voe_static.solve.return_value = None
    with pytest.raises(ProviderUnavailable, match="VOE"):
        voe.get_direct_link_from_voe("https://voe.sx/e/start")
    voe_static.solve.assert_called_once_with("https://voe.sx/e/start")
    assert voe_static.fetch.call_count == 1
    voe_static.sleep.assert_not_called()


def test_unsolved_challenge_on_the_voe_redirect_does_not_retry(voe_static):
    redirect = (
        'window.location="https://voe.sx/e/mirror"',
        "https://voe.sx/e/start",
        200,
    )
    voe_static.fetch.side_effect = [redirect, BLOCKED]
    voe_static.solve.return_value = None
    with pytest.raises(ProviderUnavailable, match="not solved"):
        voe.get_direct_link_from_voe("https://voe.sx/e/start")
    voe_static.solve.assert_called_once_with("https://voe.sx/e/mirror")
    voe_static.sleep.assert_not_called()


def test_solved_voe_challenge_still_resolves_the_video(voe_static):
    voe_static.fetch.side_effect = [BLOCKED]
    voe_static.solve.return_value = VIDEO[0]
    assert (
        voe.get_direct_link_from_voe("https://voe.sx/e/start")
        == "https://cdn.example/video.m3u8"
    )
    voe_static.solve.assert_called_once()


def test_unavailable_provider_falls_back_without_retrying(tmp_path, monkeypatch):
    episode = AniworldEpisode(
        "https://aniworld.to/anime/stream/example/staffel-1/episode-1",
        series=SimpleNamespace(
            title_cleaned="Example", release_year="2024", imdb="tt123"
        ),
        season=SimpleNamespace(season_number=1),
        episode_number=1,
        title_de="Titel",
        title_en="Title",
        selected_path=tmp_path,
        selected_language="German Dub",
    )
    monkeypatch.setattr(common, "platform", SimpleNamespace(system=lambda: "Linux"))
    monkeypatch.setattr(
        common,
        "check_downloaded",
        Mock(
            return_value={"exists": False, "audio_langs": set(), "video_langs": set()}
        ),
    )
    monkeypatch.setattr(
        type(episode), "provider_attempt_order", lambda self: ("VOE", "Vidoza")
    )
    attempts = []

    def stream(self):
        attempts.append(self.selected_provider)
        if self.selected_provider == "VOE":
            raise ProviderUnavailable("VOE challenge was not solved")
        raise ValueError("Vidoza is down")

    monkeypatch.setattr(type(episode), "stream_url", property(stream))
    with pytest.raises(RuntimeError, match="VOE"):
        episode.download()
    assert attempts == ["VOE", "Vidoza", "Vidoza", "Vidoza"]


def _blocked_voe_episode(tmp_path, monkeypatch, attempts, block=None):
    episode = AniworldEpisode(
        "https://aniworld.to/anime/stream/example/staffel-1/episode-1",
        series=SimpleNamespace(
            title_cleaned="Example", release_year="2024", imdb="tt123"
        ),
        season=SimpleNamespace(season_number=1),
        episode_number=1,
        title_de="Titel",
        title_en="Title",
        selected_path=tmp_path,
        selected_language="German Dub",
    )
    monkeypatch.setattr(common, "platform", SimpleNamespace(system=lambda: "Linux"))
    monkeypatch.setattr(
        common,
        "check_downloaded",
        Mock(
            return_value={"exists": False, "audio_langs": set(), "video_langs": set()}
        ),
    )
    monkeypatch.setattr(
        type(episode), "provider_attempt_order", lambda self: ("VOE", "Doodstream")
    )

    def stream(self):
        attempts.append(self.selected_provider)
        if block:
            block(self)
        if self.selected_provider == "VOE":
            raise voe._VOEBlocked("VOE still blocked after challenge (HTTP 403)")
        raise ValueError("Doodstream is down")

    monkeypatch.setattr(type(episode), "stream_url", property(stream))
    return episode


def test_blocked_voe_falls_back_by_default(tmp_path, monkeypatch):
    attempts = []
    episode = _blocked_voe_episode(tmp_path, monkeypatch, attempts)
    with pytest.raises(RuntimeError, match="VOE"):
        episode.download()
    assert attempts == ["VOE", "Doodstream", "Doodstream", "Doodstream"]


def test_blocked_voe_does_not_fall_back_when_asked_to_hold(tmp_path, monkeypatch):
    monkeypatch.setenv("ANIWORLD_NO_FALLBACK_ON_BLOCK", "1")
    attempts = []
    episode = _blocked_voe_episode(tmp_path, monkeypatch, attempts)
    with pytest.raises(RuntimeError, match="VOE still blocked"):
        episode.download()
    assert attempts == ["VOE"]


def _unfinished_player_verification(monkeypatch):
    """Let the real player wait run out, as S.to's /r gate did on the NAS."""
    page = Mock()
    page.evaluate.return_value = None
    monkeypatch.setattr(captcha, "_solving", lambda url: contextlib.nullcontext())
    monkeypatch.setattr(
        captcha,
        "_browser",
        lambda url, offscreen: contextlib.nullcontext((Mock(), page)),
    )
    monkeypatch.setattr(captcha, "_captcha_timeout", lambda default: 0)

    def block(episode):
        captcha.wait_for_player(
            episode.url, episode.selected_provider, "German Dub", "1"
        )

    return block


def test_unfinished_player_verification_stops_when_asked_to_hold(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setenv("ANIWORLD_NO_FALLBACK_ON_BLOCK", "1")
    attempts = []
    block = _unfinished_player_verification(monkeypatch)
    episode = _blocked_voe_episode(tmp_path, monkeypatch, attempts, block)
    with pytest.raises(RuntimeError, match="not falling back") as raised:
        episode.download()
    assert attempts == ["VOE"]
    assert "Player verification did not finish" in str(raised.value)
    assert (
        f"Captcha stop: VOE blocked for {episode.url} (Player verification"
        in caplog.text
    )
    assert re.search(
        r"other providers skipped|verification was not solved", caplog.text
    )


def test_unfinished_player_verification_tries_each_provider_once(tmp_path, monkeypatch):
    attempts = []
    block = _unfinished_player_verification(monkeypatch)
    episode = _blocked_voe_episode(tmp_path, monkeypatch, attempts, block)
    with pytest.raises(RuntimeError, match="failed for all providers"):
        episode.download()
    assert attempts == ["VOE", "Doodstream"]


def test_a_deleted_voe_video_still_falls_back_when_holding(voe_static, monkeypatch):
    monkeypatch.setenv("ANIWORLD_NO_FALLBACK_ON_BLOCK", "1")
    voe_static.fetch.return_value = ("gone", "https://voe.sx/e/start", 404)
    with pytest.raises(ProviderUnavailable) as raised:
        voe.get_direct_link_from_voe("https://voe.sx/e/start")
    assert not isinstance(raised.value, ProviderBlocked)


def test_an_unsolved_voe_challenge_counts_as_blocked(voe_static):
    voe_static.fetch.side_effect = [BLOCKED]
    voe_static.solve.return_value = None
    with pytest.raises(ProviderBlocked):
        voe.get_direct_link_from_voe("https://voe.sx/e/start")


@pytest.mark.parametrize("redirect", [False, True])
def test_voe_keeps_the_chromium_dependency_error(monkeypatch, redirect):
    source = "https://voe.example/e/start"
    challenge = "https://mirror.example/e/episode" if redirect else source
    responses = [("verification required", challenge, 403)]
    if redirect:
        responses.insert(0, (f"window.location='{challenge}'", source, 200))
    fetch = Mock(side_effect=responses)
    browser = Mock(
        side_effect=ChromiumDependencyError("Chromium cannot load libnspr4.so")
    )
    monkeypatch.setattr(voe, "_voe_get", fetch)
    monkeypatch.setattr(voe, "is_captcha_page", lambda html, status: status == 403)
    monkeypatch.setattr(voe, "solve_captcha_page", browser)

    with pytest.raises(ChromiumDependencyError, match=r"libnspr4\.so"):
        voe.get_direct_link_from_voe(source)

    browser.assert_called_once_with(challenge)
    assert fetch.call_count == len(responses)


def test_missing_chromium_error_survives_modal_solver(monkeypatch, tmp_path):
    from patchright import sync_api

    from aniworld import autodeps

    monkeypatch.setenv("ANIWORLD_NO_AUTO_INSTALL", "1")
    runtime = MagicMock()
    runtime.chromium.executable_path = str(tmp_path / "missing-chromium")
    playwright = MagicMock()
    playwright.return_value.__enter__.return_value = runtime
    monkeypatch.setattr(sync_api, "sync_playwright", playwright)
    monkeypatch.setattr(autodeps, "_ensure_xvfb", Mock())
    with pytest.raises(RuntimeError, match="python -m patchright install chromium"):
        captcha.solve_sto_modal(
            "https://serienstream.to/serie/example/staffel-1/episode-1",
            "VOE",
            "Deutsch",
        )
    runtime.chromium.launch.assert_not_called()
    runtime.chromium.launch_persistent_context.assert_not_called()


def test_failed_modal_does_not_cache_serienstream_url(monkeypatch):
    episode = sto.SerienstreamEpisode(
        "https://serienstream.to/serie/example/staffel-1/episode-1"
    )
    redirect = "https://serienstream.to/r?t=example"
    monkeypatch.setattr(sto.SerienstreamEpisode, "provider_link", lambda *a: redirect)
    monkeypatch.setattr(
        sto, "sto_get", lambda *a: SimpleNamespace(url=redirect, text="<html></html>")
    )
    solve = Mock(return_value=None)
    monkeypatch.setattr(captcha, "solve_sto_modal", solve)
    for _ in range(2):
        with pytest.raises(ValueError, match="Failed to resolve provider URL"):
            _ = episode.stream_url
    assert solve.call_count == 2


def test_force_cancel_skips_the_remaining_providers_and_retries(monkeypatch, tmp_path):
    from aniworld.models.common import common

    episode = SimpleNamespace(
        url="https://s.to/serie/example/staffel-1/episode-1",
        _episode_path=tmp_path / "Example S01E001.mkv",
        _folder_path=tmp_path,
        _base_folder=tmp_path,
    )
    attempts = []

    def captcha_was_cancelled(path):
        attempts.append(path)
        raise RuntimeError("CAPTCHA browser closed")

    monkeypatch.setattr(common.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        common, "_get_provider_attempt_order", lambda self: ["VOE", "Filemoon"]
    )
    monkeypatch.setattr(common, "_prepare_resolution_naming", lambda self: None)
    monkeypatch.setattr(common, "_set_selected_provider", lambda *args: None)
    monkeypatch.setattr(common, "_reset_provider_resolution_cache", lambda self: None)
    monkeypatch.setattr(common, "check_downloaded", captcha_was_cancelled)
    monkeypatch.setattr(common, "_cleanup_episode_download", lambda self: None)
    monkeypatch.setattr(common, "_force_cancel_requested", lambda: bool(attempts))

    with pytest.raises(common.DownloadCancelled):
        common.download(episode)
    assert len(attempts) == 1


@pytest.fixture
def failing_provider(monkeypatch):
    from aniworld.models.common import common

    attempts = Mock()
    monkeypatch.setattr(common.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        common, "_get_provider_attempt_order", lambda e: ["VOE", "Vidoza"]
    )
    monkeypatch.setattr(common, "_set_selected_provider", Mock())
    monkeypatch.setattr(common, "_prepare_resolution_naming", Mock())
    monkeypatch.setattr(common, "_reset_provider_resolution_cache", attempts)
    monkeypatch.setattr(common, "_cleanup_episode_download", Mock())
    monkeypatch.setattr(common, "_remove_episode_dirs", Mock())
    monkeypatch.setattr(common, "_force_cancel_requested", lambda: False)
    monkeypatch.setattr(common, "_wait_before_retry", lambda seconds: True)
    monkeypatch.setattr(common, "_media_title", lambda e: "Example")
    monkeypatch.setattr(common, "get_player_path", lambda: "mpv")
    monkeypatch.setattr(common, "_mpv_args", lambda e, title: [])
    return common, attempts


@pytest.mark.parametrize("action", ["download", "watch"])
def test_unsolved_site_verification_skips_remaining_attempts(failing_provider, action):
    common, attempts = failing_provider
    attempts.side_effect = captcha.SiteVerificationFailed("S.to verification")
    episode = SimpleNamespace(url="https://s.to/serie/example/staffel-1/episode-1")
    with pytest.raises(
        RuntimeError, match="other providers skipped: S.to verification"
    ):
        getattr(common, action)(episode)
    attempts.assert_called_once()


@pytest.mark.parametrize("action", ["download", "watch"])
def test_other_provider_failures_still_retry_and_fall_back(failing_provider, action):
    common, attempts = failing_provider
    attempts.side_effect = ValueError("hoster down")
    episode = SimpleNamespace(url="https://s.to/serie/example/staffel-1/episode-1")
    with pytest.raises(RuntimeError, match="failed for all providers"):
        getattr(common, action)(episode)
    assert attempts.call_count == 6
