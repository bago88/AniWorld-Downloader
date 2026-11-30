"""How many requests the Web UI answers at once."""

import pytest

from aniworld.web import app as web_app


def test_the_default_leaves_room_beside_a_busy_title_page(monkeypatch):
    monkeypatch.delenv("ANIWORLD_WEB_THREADS", raising=False)
    assert web_app._thread_count() == 8


def test_an_empty_setting_means_the_default(monkeypatch):
    monkeypatch.setenv("ANIWORLD_WEB_THREADS", " ")
    assert web_app._thread_count() == 8


@pytest.mark.parametrize("value", ["1", "16", "64"])
def test_a_valid_count_is_used(monkeypatch, value):
    monkeypatch.setenv("ANIWORLD_WEB_THREADS", value)
    assert web_app._thread_count() == int(value)


@pytest.mark.parametrize("value", ["0", "-2", "65", "many", "4.5"])
def test_an_invalid_count_falls_back_with_a_warning(monkeypatch, caplog, value):
    monkeypatch.setenv("ANIWORLD_WEB_THREADS", value)
    with caplog.at_level("WARNING", logger=web_app.logger.name):
        assert web_app._thread_count() == 8
    assert "ANIWORLD_WEB_THREADS" in caplog.text


def test_waitress_gets_the_thread_count(monkeypatch):
    import waitress

    served = {}
    monkeypatch.setenv("ANIWORLD_WEB_THREADS", "12")
    monkeypatch.setattr(waitress, "serve", lambda app, **kwargs: served.update(kwargs))
    monkeypatch.setattr(web_app, "create_app", lambda **kwargs: object())

    web_app.start_web_ui(open_browser=False)

    assert served["threads"] == 12
