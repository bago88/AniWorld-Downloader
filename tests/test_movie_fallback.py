import json

import pytest

from aniworld.web import db, movie_fallback


@pytest.mark.parametrize(
    "wanted, offered",
    [
        ("Aquaman: Lost Kingdom", "Aquaman 2: Lost Kingdom"),
        ("Joker 2 - Folie À Deux", "Joker 2: Folie À Deux"),
        ("Fast & Furious 7", "Fast and Furious 7"),
        ("Dune", "DUNE"),
        ("Godzilla (2014)", "Godzilla"),
        ("The Matrix 4 The Matrix: Resurrections", "The Matrix Resurrections"),
    ],
)
def test_the_same_film_under_another_spelling(wanted, offered):
    assert movie_fallback.same_film(wanted, offered)


@pytest.mark.parametrize(
    "wanted, offered",
    [
        ("Fast & Furious 7", "Fast & Furious 8"),
        ("Aquaman: Lost Kingdom", "Aquaman and the Lost Kingdom"),
        ("Aquaman", "Aquaman: Lost Kingdom"),
        ("Joker", "Joker 2"),
        ("Joker 2: Folie à Deux", "Joker 3: Folie à Deux"),
        ("Batman", "The Batman"),
    ],
)
def test_a_different_film_is_never_taken(wanted, offered):
    assert not movie_fallback.same_film(wanted, offered)


def _hits(table):
    return lambda site, title: [{"title": t, "url": u} for t, u in table.get(site, [])]


def test_the_first_site_with_one_matching_film_wins(monkeypatch):
    monkeypatch.setattr(
        movie_fallback.sitesearch,
        "search",
        _hits(
            {
                "megakino": [("Aquaman", "https://megakino/1"), ("Aquaman 2: Lost Kingdom", "https://megakino/2")],
                "filmo": [("Aquaman and the Lost Kingdom", "https://filmo/2")],
            }
        ),
    )
    assert movie_fallback.find_replacement("Aquaman: Lost Kingdom", {"filmpalast"}) == (
        "megakino",
        "https://megakino/2",
    )


def test_two_matching_hits_on_one_site_are_skipped(monkeypatch):
    monkeypatch.setattr(
        movie_fallback.sitesearch,
        "search",
        _hits({"megakino": [("Dune", "https://m/1"), ("Dune", "https://m/2")], "filmo": [("Dune", "https://f/1")]}),
    )
    assert movie_fallback.find_replacement("Dune", set()) == ("filmo", "https://f/1")


def _failed_item(url, source="manual"):
    queue_id = db.add_to_queue("Joker 2 - Folie À Deux", url, [url], "German Dub", "VOE", source=source)
    db.set_queue_status(queue_id, "failed")
    return db.get_queue_item(queue_id)


def test_a_failed_film_is_queued_from_the_next_site(monkeypatch):
    monkeypatch.setattr(
        movie_fallback.sitesearch,
        "search",
        _hits({"megakino": [("Joker 2: Folie À Deux", "https://megakino34.com/action/4744-joker.html")]}),
    )
    item = _failed_item("https://filmpalast.to/stream/joker-2-folie-a-deux")

    new_id = movie_fallback.requeue(item)

    new = db.get_queue_item(new_id)
    assert new["series_url"] == "https://megakino34.com/action/4744-joker.html"
    assert new["status"] == "queued"
    assert new["source"] == "fallback:filmpalast,megakino"
    notes = json.loads(db.get_queue_item(item["id"])["errors"])
    assert notes[-1]["error"] == f"Replacement: MegaKino (queue item {new_id})"


def test_sites_already_tried_are_not_tried_again(monkeypatch):
    searched = []
    monkeypatch.setattr(
        movie_fallback.sitesearch, "search", lambda site, title: searched.append(site) or []
    )
    item = _failed_item("https://filmo.to/movies/joker", source="fallback:filmpalast,megakino")

    assert movie_fallback.requeue(item) is None
    assert set(searched) == {"kinox"}
    notes = json.loads(db.get_queue_item(item["id"])["errors"])
    assert notes[-1]["error"] == "No replacement source found on the other film sites"


def test_nothing_happens_while_switched_off_or_for_series(monkeypatch):
    started = []
    monkeypatch.setattr(movie_fallback.threading, "Thread", lambda **kw: started.append(kw) or None)
    film = _failed_item("https://filmpalast.to/stream/joker-2-folie-a-deux")
    movie_fallback.after_failure(film)
    assert started == []

    monkeypatch.setenv("ANIWORLD_MOVIE_FALLBACK", "1")
    series = dict(film, episodes=json.dumps(["a", "b"]))
    movie_fallback.after_failure(series)
    anime = dict(film, series_url="https://aniworld.to/anime/stream/x")
    movie_fallback.after_failure(anime)
    assert started == []


def test_the_title_is_searched_without_its_year_and_by_its_subtitle(monkeypatch):
    searched = []

    def search(site, term):
        searched.append((site, term))
        found = {"Resurrections": [("The Matrix Resurrections", "https://filmo/matrix")]}
        return [{"title": t, "url": u} for t, u in found.get(term, []) if site == "filmo"]

    monkeypatch.setattr(movie_fallback.sitesearch, "search", search)
    title = "The Matrix 4 The Matrix: Resurrections"
    assert movie_fallback.find_replacement(title, {"filmpalast"}) == ("filmo", "https://filmo/matrix")
    assert ("megakino", title) in searched
    assert ("megakino", "Resurrections") in searched
    assert movie_fallback.search_terms("Godzilla (2014)") == ["Godzilla"]


def test_a_year_in_the_title_picks_the_film_of_that_year(monkeypatch):
    monkeypatch.setattr(
        movie_fallback.sitesearch,
        "search",
        _hits(
            {
                "megakino": [("Godzilla", "https://m/1998")],
                "filmo": [("Godzilla", "https://f/1998"), ("Godzilla", "https://f/2014")],
            }
        ),
    )
    years = {"https://m/1998": 1998, "https://f/1998": 1998, "https://f/2014": 2014}
    monkeypatch.setattr(movie_fallback, "page_year", years.get)
    assert movie_fallback.find_replacement("Godzilla (2014)", {"filmpalast"}) == ("filmo", "https://f/2014")
