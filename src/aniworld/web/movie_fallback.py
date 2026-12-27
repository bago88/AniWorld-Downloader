"""A film that failed on every hoster of its site is tried once on each other film site.

The other sites are searched for the same title. Only a single hit whose title
reads the same counts: a sequel number one site writes and another leaves out
("Aquaman 2: Lost Kingdom") is allowed, nothing else. The new queue item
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


def site_of(url):
    return next((site for site, host in SITE_HOSTS.items() if host.search(url or "")), None)


def _comparable(title):
    return _normalise_title(title).replace("&", "and")


def same_film(wanted, offered):
    """The same title, give or take one sequel number one of them leaves out."""
    a, b = _comparable(wanted), _comparable(offered)
    if a == b:
        return True
    a_bare = " ".join(_SEQUEL_NUMBER.sub(" ", a).split())
    b_bare = " ".join(_SEQUEL_NUMBER.sub(" ", b).split())
    one_side_numbered = (a_bare == a) != (b_bare == b)
    return one_side_numbered and a_bare == b_bare


def tried_sites(item):
    source = item.get("source") or ""
    tried = source[len(SOURCE_PREFIX):].split(",") if source.startswith(SOURCE_PREFIX) else []
    first = site_of(item.get("series_url"))
    return {site for site in [*tried, first] if site}


def find_replacement(title, tried):
    """(site, url) of the one matching film on the next untried site, else None."""
    for site in SITES:
        if site in tried:
            continue
        hits = [hit for hit in sitesearch.search(site, title) if same_film(title, hit["title"])]
        urls = {hit["url"] for hit in hits}
        if len(urls) == 1:
            return site, urls.pop()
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
