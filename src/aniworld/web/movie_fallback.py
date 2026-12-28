"""A film that failed on every hoster of its site is tried once on each other film site.

The other sites are searched for the same title, without a year behind it, and
for its subtitle. Only a single hit whose title reads the same counts: a sequel
number one site writes and another leaves out ("Aquaman 2: Lost Kingdom") is
allowed, as is a word written twice ("The Matrix 4 The Matrix: Resurrections").
A year in the title ("Godzilla (2014)") must be the year on the hit's page. The new queue item
remembers every site tried so far, so a film that fails everywhere stops.
"""

import json
import re
import threading

from ..logger import get_logger
from . import db, sitesearch
from .media import _normalise_title

logger = get_logger(__name__)

SITES = ("megakino", "filmo", "filmpalast", "kinox")
SITE_HOSTS = {
    "megakino": re.compile(r"megakino", re.I),
    "filmo": re.compile(r"filmo\.", re.I),
    "filmpalast": re.compile(r"filmpalast\.", re.I),
    "kinox": re.compile(r"kinox\.", re.I),
}
SITE_LABELS = {"megakino": "MegaKino", "filmo": "Filmo", "filmpalast": "FilmPalast", "kinox": "Kinox"}
SOURCE_PREFIX = "fallback:"
# A sequel number with a subtitle after it, as in "aquaman 2 lost kingdom"
_SEQUEL_NUMBER = re.compile(r"(?<!\S)\d{1,2}(?= \S)")
_YEAR_SUFFIX = re.compile(r"\s*\((\d{4})\)\s*$")
_SUBTITLE = re.compile(r":\s+|\s+[-\u2013]\s+")


def site_of(url):
    return next((site for site, host in SITE_HOSTS.items() if host.search(url or "")), None)


def _comparable(title):
    return _normalise_title(title).replace("&", "and")


def title_and_year(title):
    """("Godzilla", 2014) for "Godzilla (2014)", the year None when there is none."""
    match = _YEAR_SUFFIX.search(title or "")
    if not match:
        return (title or "").strip(), None
    return title[: match.start()].strip(), int(match.group(1))


def same_film(wanted, offered):
    """The same title, give or take one sequel number one of them leaves out
    and words written twice."""
    a = _comparable(title_and_year(wanted)[0])
    b = _comparable(title_and_year(offered)[0])
    if a == b:
        return True
    a_bare = " ".join(_SEQUEL_NUMBER.sub(" ", a).split())
    b_bare = " ".join(_SEQUEL_NUMBER.sub(" ", b).split())
    one_side_numbered = (a_bare == a) != (b_bare == b)
    if one_side_numbered and a_bare == b_bare:
        return True
    extra = set(a.split()) ^ set(b.split())
    if not extra:
        return True
    # Only a sequel number in front of a subtitle may be missing on one side
    return one_side_numbered and set(a_bare.split()) == set(b_bare.split())


def tried_sites(item):
    source = item.get("source") or ""
    tried = source[len(SOURCE_PREFIX):].split(",") if source.startswith(SOURCE_PREFIX) else []
    first = site_of(item.get("series_url"))
    return {site for site in [*tried, first] if site}


def search_terms(title):
    """The title without its year, then its subtitle, which other sites name alike."""
    bare = title_and_year(title)[0]
    terms = [bare]
    parts = _SUBTITLE.split(bare)
    if len(parts) > 1 and len(parts[-1]) >= 4:
        terms.append(parts[-1])
    return terms


def page_year(url):
    """The year a film page states, None when it cannot be read."""
    from ..entry import model_for_url

    try:
        page = model_for_url(url)
        if not hasattr(page, "release_year") and hasattr(page, "series"):
            page = page.series
        match = re.search(r"\b(?:19|20)\d{2}\b", str(page.release_year or ""))
    except Exception as exc:
        logger.warning("Film page %s not read: %s", url, exc)
        return None
    return int(match.group()) if match else None


def _matching_hits(site, title):
    hits = {}
    for term in search_terms(title):
        for hit in sitesearch.search(site, term):
            if same_film(title, hit["title"]):
                hits.setdefault(hit["url"], hit)
    return list(hits.values())


def _hit_year(hit):
    return title_and_year(hit["title"])[1] or page_year(hit["url"])


def find_replacement(title, tried):
    """(site, url) of the one matching film on the next untried site, else None."""
    year = title_and_year(title)[1]
    for site in SITES:
        if site in tried:
            continue
        hits = _matching_hits(site, title)
        if year:
            hits = [hit for hit in hits if _hit_year(hit) == year]
        if len(hits) == 1:
            return site, hits[0]["url"]
    return None


def _note(item, text):
    try:
        errors = json.loads(item.get("errors") or "[]")
    except ValueError:
        errors = []
    errors.append({"url": item.get("series_url") or "", "error": text})
    db.update_queue_errors(item["id"], errors)


def requeue(item):
    """Queue the film from another site; returns the new queue id or None."""
    tried = tried_sites(item)
    found = find_replacement(item.get("title") or "", tried)
    if found is None:
        _note(item, "No replacement source found on the other film sites")
        return None
    site, url = found
    queue_id = db.add_to_queue(
        item.get("title") or "Unknown",
        url,
        [url],
        item.get("language") or "German Dub",
        item.get("provider") or "VOE",
        username=item.get("username"),
        custom_path_id=item.get("custom_path_id"),
        source=SOURCE_PREFIX + ",".join(sorted(tried | {site})),
        reject_duplicate=True,
    )
    if queue_id:
        _note(item, f"Replacement: {SITE_LABELS[site]} (queue item {queue_id})")
        logger.info("Queued %s again from %s as item %s", item.get("title"), site, queue_id)
    return queue_id


def after_failure(item):
    """Called when a queue item failed; looks for a replacement in the background."""
    from .settings_store import movie_fallback_enabled

    episodes = json.loads(item.get("episodes") or "[]")
    if not movie_fallback_enabled() or len(episodes) != 1 or site_of(item.get("series_url")) is None:
        return
    fresh = db.get_queue_item(item["id"]) or item

    def run():
        try:
            requeue(fresh)
        except Exception:
            logger.exception("Looking for a replacement source failed")

    threading.Thread(target=run, name="movie-fallback", daemon=True).start()
