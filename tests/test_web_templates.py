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
        ("sto", ["German Dub", "English Dub"]),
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
