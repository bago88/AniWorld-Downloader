"""Page fetching for aniworld.to that refuses to parse an error page."""

from ...config import GLOBAL_SESSION, logger

_CHALLENGE_MARKERS = (
    "<title>just a moment",
    "<title>attention required",
    "<title>ddos-guard",
    "cdn-cgi/challenge-platform",
    "cf_chl_",
)


class AniworldPageError(RuntimeError):
    """aniworld.to answered, but not with the page that was asked for."""


def is_challenge_page(html):
    head = (html or "")[:20000].lower()
    return any(marker in head for marker in _CHALLENGE_MARKERS)


def fetch_page(url):
    """The page's HTML, or AniworldPageError for an HTTP error or a challenge."""
    logger.debug(f"fetching ({url})...")
    response = GLOBAL_SESSION.get(url)
    if response.status_code >= 400:
        raise AniworldPageError(
            f"aniworld.to answered HTTP {response.status_code} for {url}"
        )
    html = response.text or ""
    if is_challenge_page(html):
        raise AniworldPageError(f"aniworld.to returned a challenge page for {url}")
    return html
