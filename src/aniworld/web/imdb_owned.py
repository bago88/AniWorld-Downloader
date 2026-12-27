"""Owned titles by IMDb id, for sites that list a series under another name.

S.to calls "Overgeared" "Tempal: Item no Chikara", so no title comparison
finds it. The series page names its IMDb id, and so does the folder on disk.
Each page is read once; the id it gave is kept for good.
"""

import re
import threading
import time

from ..config import ANIWORLD_SERIES_PATTERN, STO_HOST_RE
from ..logger import get_logger
from . import db, media

logger = get_logger(__name__)

STATE_KEY = "imdb_by_url"
IMDB_LINK = re.compile(r"imdb\.com/title/(tt\d+)")
LIBRARY_ID = re.compile(r"\[imdbid-(tt\d+)\]")
LOOKUPS_PER_CALL = 40
LOOKUP_PAUSE = 0.5
MAX_REMEMBERED = 5000

_lock = threading.Lock()


def _page_text(url):
    if STO_HOST_RE.match(url):
        from ..models.s_to.http import response_text, sto_get

        return response_text(sto_get(url), url)
    from ..models.common.http import get_html

    return get_html(url)


def _series_page(url):
    """Whether the URL is a series page this lookup can read."""
    if ANIWORLD_SERIES_PATTERN.match(url):
        return True
    return bool(STO_HOST_RE.match(url)) and "/serie/" in url and url.count("/") <= 4


def _imdb_of(url):
    try:
        match = IMDB_LINK.search(_page_text(url))
    except Exception as exc:
        logger.warning("IMDb lookup failed for %s: %s", url, exc)
        return None
    return match.group(1) if match else ""


def library_ids():
    """IMDb ids written into the names of the library's folders and files."""
    ids = set()
    for name in media.library_title_names():
        ids.update(LIBRARY_ID.findall(name))
    return ids


def owned_urls(urls):
    """The URLs among these whose series is in the library by its IMDb id.

    Pages not read yet are read now, at most LOOKUPS_PER_CALL per call; the
    rest wait for the next call. A failed read is tried again next time.
    """
    urls = [url for url in dict.fromkeys(urls or ()) if isinstance(url, str) and _series_page(url)]
    with _lock:
        known = db.get_recommendation_state(STATE_KEY) or {}
        unknown = [url for url in urls if url not in known][:LOOKUPS_PER_CALL]
        for index, url in enumerate(unknown):
            if index:
                time.sleep(LOOKUP_PAUSE)
            found = _imdb_of(url)
            if found is not None:
                known[url] = found
        if unknown:
            if len(known) > MAX_REMEMBERED:
                known = dict(list(known.items())[-MAX_REMEMBERED:])
            db.set_recommendation_state(STATE_KEY, known)
    ids = library_ids()
    return [url for url in urls if known.get(url) in ids]
