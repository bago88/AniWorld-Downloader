import pytest

from aniworld.web import db, imdb_owned, media

TEMPAL = "https://s.to/serie/tempal-item-no-chikara"
NARUTO = "https://aniworld.to/anime/stream/naruto"
PAGES = {
    TEMPAL: '<a href="https://www.imdb.com/title/tt43691353/">IMDb</a>',
    NARUTO: '<a href="https://www.imdb.com/title/tt0409591/">IMDb</a>',
}


@pytest.fixture
def pages(monkeypatch):
    """Serve PAGES, count the reads, and keep the remembered ids in a dict."""
    reads = []
    store = {}

    def read(url):
        reads.append(url)
        if url not in PAGES:
            raise OSError("down")
        return PAGES[url]

    monkeypatch.setattr(imdb_owned, "_page_text", read)
    monkeypatch.setattr(imdb_owned, "LOOKUP_PAUSE", 0)
    monkeypatch.setattr(db, "get_recommendation_state", lambda key: store.get(key))
    monkeypatch.setattr(db, "set_recommendation_state", store.__setitem__)
    monkeypatch.setattr(
        media, "library_title_names", lambda: {"Overgeared (2026-2026) [imdbid-tt43691353]", "Bleach"}
    )
    return reads


def test_a_series_listed_under_another_name_is_owned_by_its_imdb_id(pages):
    assert imdb_owned.owned_urls([TEMPAL, NARUTO]) == [TEMPAL]


def test_each_page_is_read_once(pages):
    imdb_owned.owned_urls([TEMPAL, NARUTO])
    imdb_owned.owned_urls([TEMPAL, NARUTO])
    assert pages == [TEMPAL, NARUTO]


def test_a_failed_read_is_tried_again(pages):
    down = "https://s.to/serie/down"
    imdb_owned.owned_urls([down])
    imdb_owned.owned_urls([down])
    assert pages == [down, down]


def test_only_series_pages_of_aniworld_and_sto_are_read(pages):
    imdb_owned.owned_urls(
        ["https://filmpalast.to/stream/heat", "https://s.to/serie/x/staffel-1", "https://example.com/serie/y", 7]
    )
    assert pages == []


def test_reads_per_call_are_capped(pages, monkeypatch):
    monkeypatch.setattr(imdb_owned, "LOOKUPS_PER_CALL", 2)
    imdb_owned.owned_urls([f"https://s.to/serie/s{i}" for i in range(5)])
    assert len(pages) == 2


def test_the_endpoint_answers_nothing_while_switched_off(client, pages):
    assert client.post("/api/owned-by-imdb", json={"urls": [TEMPAL]}).get_json() == {"owned": []}
    assert pages == []


def test_the_endpoint_names_the_owned_urls(client, pages, monkeypatch):
    monkeypatch.setenv("ANIWORLD_IMDB_MATCH", "1")
    response = client.post("/api/owned-by-imdb", json={"urls": [TEMPAL, NARUTO]})
    assert response.get_json() == {"owned": [TEMPAL]}


def test_the_home_page_tells_the_script_when_switched_on(client, monkeypatch):
    assert 'data-imdb-match="1"' not in client.get("/").get_data(as_text=True)
    monkeypatch.setenv("ANIWORLD_IMDB_MATCH", "1")
    assert 'data-imdb-match="1"' in client.get("/").get_data(as_text=True)
