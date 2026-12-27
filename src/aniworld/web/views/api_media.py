"""Search, browse and the series/season/episode endpoints."""

import ipaddress
import re
import socket
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from curl_cffi.requests.exceptions import HTTPError as CurlHTTPError
from curl_cffi.requests.exceptions import RequestException as CurlRequestException
from flask import Response, abort, jsonify, request
from niquests.exceptions import HTTPError, RequestException
from niquests.packages.urllib3 import PoolManager, ResolverDescription
from niquests.packages.urllib3.backend import HttpVersion
from niquests.packages.urllib3.util import parse_url

from ...config import CA_CERT_BUNDLE, DEFAULT_USER_AGENT, GLOBAL_SESSION
from ...extractors.provider.hanime_tv import fetch_hanime_trending
from ...logger import get_logger
from ...models.common import clean_title
from ...models.mangafire_to.series import _get as get_mangafire
from ...models.moflix_stream.http import MoflixError
from ...providers import normalize_url, resolve_provider
from ...search import (
    GENRE_PAGE_SIZE,
    fetch_all_popular_animes,
    fetch_all_popular_series,
    fetch_burningseries_series,
    fetch_filmo_movies,
    fetch_filmo_page,
    fetch_filmpalast_list,
    fetch_filmpalast_movies,
    fetch_filmpalast_top_movies,
    fetch_genre_animes,
    fetch_kinox_movies,
    fetch_kinox_popular_movies,
    fetch_moflix_movies,
    fetch_new_animes,
    fetch_new_series,
    fetch_popular_animes,
    fetch_popular_movies,
    fetch_popular_series,
    fetch_year_animes,
    random_anime,
)
from .. import media, sitesearch
from ..settings_store import browse_more_enabled, english_sub_disabled, imdb_match_enabled

logger = get_logger(__name__)

_PROXY_IMAGE_TYPES = frozenset(
    {"image/avif", "image/gif", "image/jpeg", "image/png", "image/webp"}
)
_MAX_PROXY_IMAGE_BYTES = 8 * 1024 * 1024

# Browse rows change slowly, so cache them for an hour per process. Genre slugs
# and pages come from the request, so the cache drops its least used entries.
BROWSE_TTL = 3600
BROWSE_CACHE_SIZE = 256
_browse_cache = OrderedDict()
_browse_lock = threading.Lock()

# Deep enough for anyone scrolling a genre; past it a request would make the
# server crawl a whole site.
GENRE_MAX_PAGE = 50

# Sites that list one movie per page instead of seasons.
SINGLE_PAGE_SITES = ("MegaKino", "FilmPalast", "Filmo")

# These resolve their stream per episode, so the language is read once at the
# season level instead of probing every episode.
SEASON_LEVEL_LANGUAGE_SITES = ("Kinox", "BurningSeries")
# Sites whose season pages list every episode, so a season overview can read
# them all at once and tell which seasons are already on disk.
SEASON_PAGE_SITES = ("AniWorld", "SerienStream")
SEASON_PAGE_READERS = 6

# Sites whose season endpoint has no per-episode language information. Keeping
# the known languages here avoids probing every episode just to build the list.
SEASON_LANGUAGE_OVERRIDES = {"Moflix": ("German Dub",)}

# These take the language at construction time instead of resolving it lazily,
# and only carry dubs. Building them with the user's default would fail outright
# for anyone who picked a sub track, so pin one the site actually has.
PINNED_LANGUAGE_SITES = ("MegaKino", "Filmo")


def _build_kwargs(provider):
    """Extra constructor arguments a site needs before it can be built at all."""
    if provider.name in PINNED_LANGUAGE_SITES:
        return {"selected_language": "German Dub"}
    return {}


def register(bp):
    bp.add_url_rule("/search", view_func=search, methods=["POST"])
    bp.add_url_rule("/series", view_func=series)
    bp.add_url_rule("/seasons", view_func=seasons)
    bp.add_url_rule("/episodes", view_func=episodes)
    bp.add_url_rule("/providers", view_func=providers)
    bp.add_url_rule("/random", view_func=random_title)
    bp.add_url_rule("/proxy-image", view_func=proxy_image)
    bp.add_url_rule("/downloaded-folders", view_func=downloaded_folders)
    bp.add_url_rule("/owned-by-imdb", view_func=owned_by_imdb, methods=["POST"])
    bp.add_url_rule("/genres", view_func=genres)
    bp.add_url_rule("/genre", view_func=genre)
    for path, key, fetch in _BROWSE_ROWS:
        bp.add_url_rule(
            path,
            endpoint=f"browse_{key}",
            view_func=_make_browse_view(key, fetch),
        )
    bp.add_url_rule("/popular-animes/all", view_func=popular_animes_all)
    bp.add_url_rule("/new-animes/more", view_func=new_animes_more)
    for path, view in _BROWSE_MORE_VIEWS:
        bp.add_url_rule(path, view_func=view)


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------
def search():
    data = request.get_json(silent=True) or {}
    keyword = (data.get("keyword") or "").strip()
    site = (data.get("site") or "aniworld").strip()
    if not keyword:
        return jsonify({"error": "keyword is required"}), 400

    try:
        if site == "htv":
            results = _search_hanime(keyword)
        else:
            results = [
                {
                    "title": item["title"],
                    "url": item["url"],
                    "poster_url": media.proxy_image(item["poster"]),
                    "quality": item.get("quality", ""),
                }
                for item in sitesearch.search(site, keyword, raise_errors=True)
            ]
    except MoflixError as exc:
        return jsonify({"error": str(exc)}), 502
    except Exception as exc:
        logger.warning("Search on %s failed (%s)", site, type(exc).__name__)
        return jsonify({"error": f"Search on {site} failed. Please try again."}), 502
    return jsonify({"results": results})


def _search_hanime(keyword):
    """hanime groups sequels under one slug family, show one card per franchise."""
    from ...search import query_hanime

    hits = query_hanime(keyword) or []
    return [
        {
            "title": re.sub(r"\s+\d+$", "", hit.get("name", "")).strip(),
            "url": f"https://hanime.tv/videos/hentai/{hit['slug']}",
            "poster_url": media.proxy_image(
                hit.get("cover_url") or hit.get("poster_url") or ""
            ),
        }
        for hit in _one_per_franchise(hits)
    ]


def _one_per_franchise(hits):
    """Hits with a slug, skipping sequels whose slug only adds a -N suffix."""
    seen = set()
    for hit in hits:
        slug = hit.get("slug", "")
        if not slug:
            continue
        franchise = re.sub(r"-\d+$", "", slug)
        if franchise in seen:
            continue
        seen.add(franchise)
        yield hit


# ---------------------------------------------------------------------------
# Series / seasons / episodes
# ---------------------------------------------------------------------------
def _requested_url():
    url = request.args.get("url", "").strip()
    return url or None


def _hanime_fallback_title(url):
    slug = url.rstrip("/").split("/")[-1]
    title = re.sub(r"-\d+$", "", slug).replace("-", " ").strip()
    return title.title() if title else slug


def series():
    url = _requested_url()
    if not url:
        return jsonify({"error": "url is required"}), 400

    provider = None
    try:
        url = normalize_url(url)
        provider = resolve_provider(url)
        found = _series_model(provider, url)
        return jsonify(
            {
                "title": found.title,
                "poster_url": media.proxy_image(
                    media.absolute_poster(getattr(found, "poster_url", ""), url)
                ),
                "description": getattr(found, "description", ""),
                "genres": getattr(found, "genres", []),
                "release_year": getattr(found, "release_year", ""),
                "imdb": getattr(found, "imdb", None) or None,
                **_release(found),
            }
        )
    except Exception as exc:
        # hanime pages often fail to parse; a title from the slug still works
        if provider is not None and provider.name == "HanimeTV":
            logger.warning("Hanime series fallback for %s: %s", url, exc)
            return jsonify(
                {
                    "title": _hanime_fallback_title(url),
                    "poster_url": "",
                    "description": "",
                    "genres": [],
                    "release_year": "",
                    "imdb": None,
                }
            )
        logger.exception("Series fetch failed")
        return jsonify({"error": str(exc)}), 500


def _release(found):
    """The release name and quality label, on the movie sites that name them."""
    try:
        return {
            "release": getattr(found, "release_name", "") or "",
            "quality": getattr(found, "quality", "") or "",
        }
    except Exception as exc:
        logger.warning("Release quality not read: %s", exc)
        return {"release": "", "quality": ""}


def _hentaihaven_series_url(url):
    """A HentaiHaven episode link points back at its title page."""
    return re.sub(r"/(?:episode|season)-\d+/?$", "/", url)


def _series_model(provider, url):
    """Whatever the series endpoint reads the title, poster and details from."""
    if provider.name == "HentaiTV":
        # hentai.tv has no title pages, every search hit is a single episode
        return provider.episode_cls(url=url)
    if provider.name == "HentaiHaven":
        # The title page only links its episodes, the details sit on each one
        first = provider.series_cls(url=_hentaihaven_series_url(url)).episodes[0]
        return SimpleNamespace(
            title=first.series_title,
            poster_url=first.poster_url,
            description=first.description,
            genres=first.genres,
            release_year=first.release_year,
        )
    return provider.series_cls(url=url, **_build_kwargs(provider))


def seasons():
    url = _requested_url()
    if not url:
        return jsonify({"error": "url is required"}), 400

    provider = None
    try:
        url = normalize_url(url)
        provider = resolve_provider(url)
        if provider.name in SINGLE_PAGE_SITES:
            return jsonify({"seasons": _single_page_seasons(provider, url)})
        if provider.name in media.SELF_HOSTED_LANGUAGES:
            # Neither site has seasons. HentaiHaven's count fills in once the
            # episodes load, counting them here would fetch the page twice.
            return jsonify(
                {
                    "seasons": [
                        {
                            "url": url,
                            "season_number": 1,
                            "episode_count": 1 if provider.name == "HentaiTV" else None,
                            "are_movies": False,
                        }
                    ]
                }
            )

        started = time.monotonic()
        found = provider.series_cls(url=url)
        # burning-series has no per-season count on the series page, reading it
        # here would fetch every season up front. The count fills in when a
        # season is expanded instead.
        defer_counts = provider.name == "BurningSeries"
        output = request.args.get("mangafire_format") or media.mangafire_format()
        listed = (
            found.download_items(output)
            if provider.name == "MangaFire"
            and output.strip().lower() in ("cbz", "epub")
            else found.seasons
        )
        season_pages = provider.name in SEASON_PAGE_SITES
        complete = set()
        if season_pages:
            _load_season_pages(listed)
            complete = media.complete_seasons(found, listed)
        result = [
            {
                "url": season.url,
                "season_number": season.season_number,
                "episode_count": None if defer_counts else season.episode_count,
                "are_movies": getattr(season, "are_movies", False),
                "chapter_type": getattr(season, "chapter_type", ""),
                "is_volume": getattr(season, "is_volume", False),
                "downloaded": season.url in complete,
                "languages": _season_languages(season) if season_pages else [],
            }
            for season in listed
        ]
        logger.info(
            "Season page load: %d pages in %.2f s",
            0 if defer_counts else len(result),
            time.monotonic() - started,
        )
        return jsonify({"seasons": result})
    except Exception as exc:
        if provider is not None and provider.name == "HanimeTV":
            logger.warning("Hanime seasons fallback for %s: %s", url, exc)
            return jsonify({"seasons": []})
        logger.exception("Seasons fetch failed")
        return jsonify({"error": str(exc)}), 500


def _season_languages(season):
    """Every language any episode of the season has, from the page's flags."""
    flags = getattr(season, "episode_languages", None) or {}
    return sorted(set().union(*flags.values()))


def _load_season_pages(seasons):
    """Fetch the season pages side by side instead of one after another."""
    if len(seasons) < 2:
        return
    with ThreadPoolExecutor(SEASON_PAGE_READERS) as pool:
        list(pool.map(lambda season: season.episodes, seasons))


def _single_page_seasons(provider, url):
    """MegaKino serials list every episode on one page, surface them as one season."""
    if provider.name == "MegaKino" and "/serials/" in url.lower():
        try:
            episode = provider.episode_cls(url=url)
            if episode.is_series:
                return [
                    {
                        "url": url,
                        "season_number": 1,
                        "episode_count": len(episode.series_episodes),
                        "are_movies": False,
                    }
                ]
        except Exception as exc:
            logger.warning("MegaKino series detection failed: %s", exc)

    return [{"url": url, "season_number": 1, "episode_count": 1, "are_movies": True}]


def episodes():
    url = _requested_url()
    if not url:
        return jsonify({"error": "url is required"}), 400

    series_url = request.args.get("series_url", "").strip() or None
    provider = None
    try:
        url = normalize_url(url)
        series_url = normalize_url(series_url)
        provider = resolve_provider(url)
        if provider.name in SINGLE_PAGE_SITES:
            return jsonify({"episodes": _single_page_episodes(provider, url)})
        if provider.name == "MangaFire":
            return jsonify({"episodes": _mangafire_pages(provider, url, series_url)})
        if provider.name in media.SELF_HOSTED_LANGUAGES:
            return jsonify({"episodes": _self_hosted_episodes(provider, url)})
        return jsonify({"episodes": _season_episodes(provider, url, series_url)})
    except Exception as exc:
        if provider is not None and provider.name == "HanimeTV":
            logger.warning("Hanime episodes fallback for %s: %s", url, exc)
            return jsonify({"episodes": []})
        logger.exception("Episodes fetch failed")
        return jsonify({"error": str(exc)}), 500


def _single_page_episodes(provider, url):
    episode = provider.episode_cls(url=url, selected_language="German Dub")

    if provider.name == "MegaKino" and episode.is_series:
        return [
            {
                "url": f"{url}#mkep={entry['number']}",
                "episode_number": entry["number"],
                "title_de": "",
                "title_en": entry["label"] or f"Episode {entry['number']}",
                "downloaded": False,
                "available_languages": ["German Dub"] if entry["providers"] else [],
            }
            for entry in episode.series_episodes
        ]

    try:
        languages = media.language_labels(episode.provider_data)
    except Exception as exc:
        logger.warning("%s language detection failed: %s", provider.name, exc)
        languages = ["German Dub"]

    return [
        {
            "url": url,
            "episode_number": 1,
            "title_de": "",
            "title_en": getattr(episode, "title_cleaned", None)
            or getattr(episode, "title", ""),
            "downloaded": False,
            "available_languages": languages,
        }
    ]


def _resolve_series(provider, url, series_url):
    """Build the series a season belongs to, so the season model has its context."""
    if provider.name == "HanimeTV":
        return provider.series_cls(url=series_url or url)

    if series_url is None:
        # serienstream's own season->series fallback splits on "-" and breaks,
        # so derive the series URL here instead.
        series_url = re.sub(r"/staffel-\d+/?$", "", url)
        series_url = re.sub(r"/filme/?$", "", series_url)
    try:
        return provider.series_cls(url=series_url)
    except Exception:
        return None


def _season_episodes(provider, url, series_url):
    started = time.monotonic()
    found = _resolve_series(provider, url, series_url)

    if provider.name == "HanimeTV":
        if not found or not found.seasons:
            return []
        season = found.seasons[0]
    else:
        season = provider.season_cls(url=url, series=found)

    override_languages = SEASON_LANGUAGE_OVERRIDES.get(provider.name)
    season_languages = list(override_languages) if override_languages else None
    episode_languages = {}
    fallback_languages = None
    fallback_languages_resolved = False
    if provider.name in SEASON_PAGE_SITES:
        episode_languages = dict(getattr(season, "episode_languages", {}) or {})
    if season_languages is None and provider.name in SEASON_LEVEL_LANGUAGE_SITES:
        try:
            season_languages = list(getattr(season, "language_labels", []) or [])
        except Exception as exc:
            logger.warning("%s language detection failed: %s", provider.name, exc)
            season_languages = ["German Dub"]

    episodes = season.episodes
    downloaded_urls = media.downloaded_episode_urls(found, episodes) if found else set()
    results = []
    for episode in episodes:
        if season_languages is not None:
            languages = season_languages
        elif provider.name == "SerienStream":
            row_languages = episode_languages.get(
                getattr(episode, "season_episode_number", episode.episode_number)
            )
            if row_languages is not None:
                languages = list(row_languages)
            else:
                # Alternate/older pages may omit the row flags. Probe one
                # episode at most and reuse its labels instead of requesting
                # every episode page in the season.
                if not fallback_languages_resolved:
                    try:
                        fallback_languages = media.language_labels(
                            episode.provider_data
                        )
                    except Exception as exc:
                        logger.warning(
                            "SerienStream language detection failed: %s", exc
                        )
                        fallback_languages = ["German Dub"]
                    fallback_languages_resolved = True
                languages = fallback_languages
        elif provider.name == "AniWorld" and episode.url in episode_languages:
            languages = list(episode_languages[episode.url])
        else:
            languages = media.language_labels(episode.provider_data)
        if provider.name == "HanimeTV" and not languages:
            languages = ["Japanese"]

        results.append(
            {
                "url": episode.url,
                "episode_number": episode.episode_number,
                "title_de": getattr(episode, "title_de", ""),
                "title_en": getattr(episode, "title_en", ""),
                "downloaded": episode.url in downloaded_urls,
                "available_languages": languages,
                "released": not media.unreleased(season, episode),
                "page_count": 0,
            }
        )
    logger.info(
        "Episode list: %d episodes in %.2f s", len(results), time.monotonic() - started
    )
    return results


def _self_hosted_title(provider, episode):
    if provider.name == "HentaiTV":
        return episode.title
    # A HentaiHaven title would cost one request per episode, its URL says
    # enough. A few titles name their only video "season-1".
    kind = "Season" if "/season-" in episode.url else "Episode"
    return f"{kind} {episode.episode_number}"


def _self_hosted_episodes(provider, url):
    """hentai.tv pages hold one episode, a HentaiHaven title lists several."""
    if provider.name == "HentaiTV":
        found = [provider.episode_cls(url=url)]
    else:
        found = provider.series_cls(url=_hentaihaven_series_url(url)).episodes

    # Both name the folder after the series, the same way the download does
    series = SimpleNamespace(title_cleaned=clean_title(found[0].series_title))
    downloaded = media.downloaded_episodes(series)
    language = media.SELF_HOSTED_LANGUAGES[provider.name]

    return [
        {
            "url": episode.url,
            "episode_number": episode.episode_number,
            "title_de": "",
            "title_en": _self_hosted_title(provider, episode),
            "downloaded": (episode.season_number, episode.episode_number) in downloaded,
            "available_languages": [language],
            "page_count": 0,
        }
        for episode in found
    ]


def _mangafire_pages(provider, url, series_url):
    """A MangaFire "season" is a chapter or volume; its episodes are pages."""
    from .. import paths

    found = _resolve_series(provider, url, series_url or url)
    chapter = provider.season_cls(url=url, series=found)

    title = (
        getattr(found, "title_cleaned", None) or getattr(found, "title", "") or ""
    ).lower()
    bases = [base for base in paths.scan_bases() if base.is_dir()]

    def on_disk(page):
        if not title:
            return False
        for base in bases:
            try:
                entries = list(base.iterdir())
            except OSError:
                continue
            for folder in entries:
                if not folder.is_dir() or not folder.name.lower().startswith(title):
                    continue
                if (folder / chapter.folder_name / page.file_name).exists():
                    return True
        return False

    try:
        pages = list(getattr(chapter, "pages", []) or [])
    except Exception:
        pages = []

    return [
        {
            "url": chapter.url,
            "chapter_url": chapter.url,
            "episode_number": page.page_number,
            "page_number": page.page_number,
            "page_count": len(pages),
            "title_de": f"Page {page.page_number}",
            "title_en": f"Page {page.page_number}",
            "downloaded": on_disk(page),
            "available_languages": ["English Dub"],
        }
        for page in pages
    ]


def providers():
    url = _requested_url()
    if not url:
        return jsonify({"error": "url is required"}), 400

    try:
        url = normalize_url(url)
        provider = resolve_provider(url)
        if provider.name == "MangaFire":
            return jsonify({"providers": {}})

        episode = provider.episode_cls(url=url, **_build_kwargs(provider))
        return jsonify(
            {
                "providers": media.provider_map(
                    episode.provider_data, drop_english_sub=english_sub_disabled()
                )
            }
        )
    except Exception as exc:
        logger.exception("Providers fetch failed")
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# Misc
# ---------------------------------------------------------------------------
def random_title():
    if request.args.get("site", "aniworld").strip() == "sto":
        return jsonify({"error": "Random is not available for serienstream.to"}), 400
    url = random_anime()
    if url:
        return jsonify({"url": url})
    return jsonify({"error": "Failed to fetch random anime"}), 500


def _public_image_addresses(host):
    """Resolve once via DoH and reject any non-public address in the answer."""
    infos = GLOBAL_SESSION.resolver.getaddrinfo(
        host, None, socket.AF_UNSPEC, socket.SOCK_STREAM
    )
    addresses = []
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        ip = getattr(address, "ipv4_mapped", None) or address
        if (
            not ip.is_global
            or ip.is_multicast
            or ip.is_reserved
            or getattr(ip, "is_site_local", False)
        ):
            return []
        addresses.append(str(address))
    return addresses


def proxy_image():
    target = request.args.get("url", "").strip()
    try:
        parsed = parse_url(target)
        if parsed.scheme not in ("http", "https") or not parsed.host or parsed.auth:
            return "", 400
        host = parsed.host.strip("[]")
        addresses = _public_image_addresses(host)
    except Exception:
        return "", 400
    if not addresses:
        return "", 400

    # A request-local resolver pins the checked addresses while preserving the
    # original hostname for the Host header and TLS certificate verification.
    resolver = ResolverDescription.from_url("in-memory://default").new()
    for address in addresses:
        resolver.register(host, address)

    try:
        headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept-Encoding": "identity"}
        if "hanime" in target:
            headers["Referer"] = "https://hanime.tv/"
        # A direct pool keeps shared cookies and environment proxies out of this request.
        with (
            PoolManager(
                resolver=resolver,
                ca_certs=CA_CERT_BUNDLE,
                cert_reqs="CERT_REQUIRED",
                disabled_svn={HttpVersion.h3},
            ) as pool,
            pool.request(
                "GET",
                parsed.url,
                headers=headers,
                timeout=10,
                redirect=False,
                retries=False,
                preload_content=False,
                decode_content=False,
            ) as response,
        ):
            content_type = (
                response.headers.get("Content-Type", "")
                .partition(";")[0]
                .strip()
                .lower()
            )
            encoding = (
                response.headers.get("Content-Encoding", "identity").strip().lower()
            )
            if (
                response.status != 200
                or content_type not in _PROXY_IMAGE_TYPES
                or encoding not in ("", "identity")
            ):
                return "", 502
            body = bytearray()
            for chunk in response.stream(64 * 1024, decode_content=False):
                if len(body) + len(chunk) > _MAX_PROXY_IMAGE_BYTES:
                    return "", 502
                body.extend(chunk)
        return Response(
            bytes(body),
            content_type=content_type,
            headers={"Cache-Control": "public, max-age=3600"},
        )
    except Exception as exc:
        logger.warning("Image proxy failed for %s: %s", host, exc)
        return "", 502


def downloaded_folders():
    return jsonify({"folders": media.downloaded_folder_names()})


def owned_by_imdb():
    """Which of the posted series URLs are in the library by IMDb id."""
    if not imdb_match_enabled():
        return jsonify({"owned": []})
    from .. import imdb_owned

    urls = (request.get_json(silent=True) or {}).get("urls") or []
    return jsonify({"owned": imdb_owned.owned_urls(urls[: imdb_owned.LOOKUPS_PER_CALL * 5])})


# ---------------------------------------------------------------------------
# Genres
# ---------------------------------------------------------------------------
def genres():
    """The genre list for the discover row of whichever site is open."""
    site = (request.args.get("site") or "aniworld").strip()
    if site not in sitesearch.GENRE_SITES:
        return jsonify({"genres": []})
    results = _cached(f"genres:{site}", lambda: sitesearch.genres(site))
    if not results:
        return jsonify({"error": f"Failed to fetch genres for {site}"}), 500
    return jsonify({"genres": results})


def _genre_page(site, slug, page):
    """One page worth of a genre listing, plus whether another one follows.

    AniWorld pages its own genre listing. The other sites hand back a single
    flat list, so it is cached whole and every page is sliced out of it.
    """
    if site == "aniworld":
        return _cached(
            f"genre:{site}:{slug}:{page}",
            lambda: fetch_genre_animes(slug, page),
            raise_errors=True,
        )

    end = page * GENRE_PAGE_SIZE
    # One title more than the page needs settles whether there is anything behind it
    listing = _flat_genre_listing(site, slug, end + 1)
    results = listing["results"]
    return {
        "results": [
            {"title": item["title"], "url": item["url"], "poster_url": item["poster"]}
            for item in results[end - GENRE_PAGE_SIZE : end]
        ],
        "has_more": listing["has_more"] or len(results) > end,
    }


def _flat_genre_listing(site, slug, needed):
    """A site's genre listing, holding at least `needed` titles if it has them.

    The sites only take a limit and always crawl from the first page, so every
    fetch at least doubles the limit: scrolling to page n costs about 2n pages
    upstream rather than n squared.
    """
    key = f"genre:{site}:{slug}"
    listing = _cache_get(key)
    if listing and (listing["limit"] >= needed or not listing["has_more"]):
        return listing

    grown = 2 * listing["limit"] if listing else 0
    limit = min(max(needed, grown), GENRE_MAX_PAGE * GENRE_PAGE_SIZE + 1)
    results, has_more = sitesearch.genre_results(site, slug, limit)
    listing = {"results": results, "has_more": has_more, "limit": limit}
    _cache_put(key, listing)
    return listing


def genre():
    """One page of a genre listing, 30 titles per page."""
    site = (request.args.get("site") or "aniworld").strip()
    slug = (request.args.get("slug") or "").strip()
    if not slug or any(char in slug for char in "/\\") or slug in {".", ".."}:
        return jsonify({"error": "Invalid genre slug"}), 400
    if site not in sitesearch.GENRE_SITES:
        return jsonify({"error": f"No genre listing for {site}"}), 400

    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        return jsonify({"error": "page must be a number"}), 400
    if page > GENRE_MAX_PAGE:
        return jsonify({"error": f"page cannot be above {GENRE_MAX_PAGE}"}), 400

    try:
        data = _genre_page(site, slug, page)
    except (HTTPError, CurlHTTPError) as exc:
        if exc.response is not None and exc.response.status_code == 404:
            return jsonify({"error": f"Genre not available: {slug}"}), 404
        return jsonify({"error": f"Failed to fetch genre {slug}"}), 502
    except (RequestException, CurlRequestException):
        return jsonify({"error": f"Failed to fetch genre {slug}"}), 502
    except MoflixError as exc:
        return jsonify({"error": str(exc)}), 502
    except ValueError:
        # Sites that know their genres up front reject an unknown one outright
        return jsonify({"error": f"Genre not available: {slug}"}), 404
    if data is None:
        return jsonify({"error": f"Failed to fetch genre {slug}"}), 500

    return jsonify(
        {
            "results": [
                {**item, "poster_url": media.proxy_image(item.get("poster_url", ""))}
                for item in data["results"]
            ],
            "has_more": data["has_more"] and page < GENRE_MAX_PAGE,
            "page": page,
        }
    )


# ---------------------------------------------------------------------------
# Browse rows
# ---------------------------------------------------------------------------
def _fetch_hanime_trending():
    """Trending hanime, one card per franchise."""
    try:
        hits = fetch_hanime_trending() or []
    except Exception as exc:
        logger.warning("HTV trending fetch failed: %s", exc)
        return None

    return [
        {
            "title": hit["name"],
            "url": f"https://hanime.tv/videos/hentai/{hit['slug']}",
            "poster_url": hit.get("cover_url") or hit.get("poster_url") or "",
            "genre": ", ".join(hit.get("tags", [])[:3]),
        }
        for hit in _one_per_franchise(hit for hit in hits if hit.get("name", ""))
    ]


def _fetch_mangafire_trending():
    response = get_mangafire("https://mangafire.to/api/top-titles", timeout=20)
    items = (response.json() or {}).get("items", [])
    return [_mangafire_card(item) for item in items if isinstance(item, dict)]


def _mangafire_card(item):
    url = item.get("url", "") or ""
    if url and not url.startswith("http"):
        url = f"https://mangafire.to{url}"

    genres = [
        entry.get("title", "")
        for entry in (item.get("genres") or [])
        if isinstance(entry, dict) and entry.get("title")
    ]
    subtitle = ", ".join(genres)
    if not subtitle:
        status = item.get("status", "")
        year = item.get("year")
        parts = [
            part
            for part in (status.title() if status else "", str(year) if year else "")
            if part
        ]
        subtitle = " | ".join(parts)

    return {
        "title": item.get("title", "Unknown"),
        "url": url,
        "poster_url": item.get("poster", ""),
        "genre": subtitle,
    }


_BROWSE_ROWS = (
    ("/new-animes", "new_animes", fetch_new_animes),
    ("/popular-animes", "popular_animes", fetch_popular_animes),
    ("/new-series", "new_series", fetch_new_series),
    ("/popular-series", "popular_series", fetch_popular_series),
    ("/popular-movies", "popular_movies", fetch_popular_movies),
    ("/kinox-movies", "kinox_movies", fetch_kinox_movies),
    ("/filmpalast-movies", "filmpalast_movies", fetch_filmpalast_movies),
    ("/filmo-movies", "filmo_movies", fetch_filmo_movies),
    ("/burningseries-series", "burningseries_series", fetch_burningseries_series),
    ("/moflix-movies", "moflix_movies", fetch_moflix_movies),
    ("/htv-trending", "htv_trending", _fetch_hanime_trending),
    ("/mangafire-trending", "mangafire_trending", _fetch_mangafire_trending),
)


def _cached(key, fetch, *, raise_errors=False):
    cached = _cache_get(key)
    if cached is not None:
        return cached
    try:
        results = fetch()
    except Exception as exc:
        if raise_errors:
            raise
        logger.warning("Browse fetch '%s' failed: %s", key, exc)
        return None
    if results is not None:
        _cache_put(key, results)
    return results


def _cache_get(key):
    with _browse_lock:
        entry = _browse_cache.get(key)
        if entry is None:
            return None
        if time.time() - entry[0] >= BROWSE_TTL:
            del _browse_cache[key]
            return None
        _browse_cache.move_to_end(key)
        return entry[1]


def _cache_put(key, value):
    with _browse_lock:
        _browse_cache[key] = (time.time(), value)
        _browse_cache.move_to_end(key)
        while len(_browse_cache) > BROWSE_CACHE_SIZE:
            _browse_cache.popitem(last=False)


def _make_browse_view(key, fetch):
    def view():
        try:
            results = _cached(key, fetch, raise_errors=True)
        except MoflixError as exc:
            return jsonify({"error": str(exc)}), 502
        except Exception as exc:
            logger.warning("Browse fetch '%s' failed (%s)", key, type(exc).__name__)
            results = None
        if results is None:
            return jsonify({"error": f"Failed to fetch {key.replace('_', ' ')}"}), 500
        return jsonify(
            {
                "results": [
                    {
                        **item,
                        "poster_url": media.proxy_image(item.get("poster_url", "")),
                    }
                    for item in results
                ]
            }
        )

    view.__name__ = f"browse_{key}"
    return view


_popular_all_view = _make_browse_view("popular_animes_all", fetch_all_popular_animes)


def popular_animes_all():
    """The whole popular list behind the home page's "Load more" button."""
    if not browse_more_enabled():
        abort(404)
    return _popular_all_view()


# "Load more" under the new animes walks AniWorld's year pages, newest year
# first: next year holds the coming season, which is what the shelf shows.
NEW_ANIMES_YEARS_BACK = 2


def _new_animes_years():
    from datetime import date

    this_year = date.today().year
    return list(range(this_year + 1, this_year - NEW_ANIMES_YEARS_BACK, -1))


def new_animes_more():
    """One year page; ?year=&page= continue where the last answer pointed."""
    if not browse_more_enabled():
        abort(404)
    years = _new_animes_years()
    try:
        year = int(request.args.get("year", years[0]))
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        return jsonify({"error": "year and page must be numbers"}), 400
    if year not in years:
        return jsonify({"error": "year out of range"}), 400

    try:
        data = _cached(
            f"new_animes_year_{year}_{page}",
            lambda: fetch_year_animes(year, page),
            raise_errors=True,
        )
    except Exception as exc:
        logger.warning("Year page %s/%s failed (%s)", year, page, type(exc).__name__)
        return jsonify({"error": "Failed to fetch more new animes"}), 500

    if data["has_more"]:
        following = {"year": year, "page": page + 1}
    elif year != years[-1]:
        following = {"year": year - 1, "page": 1}
    else:
        following = None
    return jsonify(
        {
            "results": [
                {**item, "poster_url": media.proxy_image(item.get("poster_url", ""))}
                for item in data["results"]
            ],
            "next": following,
        }
    )


# ---------------------------------------------------------------------------
# "Load more" and the popular movie rows of the series and movie sites
# ---------------------------------------------------------------------------
# Lists of numbered pages are read a page at a time; this caps how deep a
# button can walk, a few hundred titles are plenty for a home page row.
BROWSE_MORE_MAX_PAGE = 20


def _browse_more_only(view):
    """The view answers 404 while the browse-more setting is off."""

    def gated():
        if not browse_more_enabled():
            abort(404)
        return view()

    gated.__name__ = view.__name__
    return gated


def _make_paged_view(key, fetch_page):
    """One page of a numbered list as {results, next}; ?page= picks it."""

    def view():
        try:
            page = max(1, int(request.args.get("page", 1)))
        except ValueError:
            return jsonify({"error": "page must be a number"}), 400
        if page > BROWSE_MORE_MAX_PAGE:
            return jsonify({"error": "page out of range"}), 400
        try:
            data = _cached(f"{key}_{page}", lambda: fetch_page(page), raise_errors=True)
        except Exception as exc:
            logger.warning(
                "Browse page %s/%s failed (%s)", key, page, type(exc).__name__
            )
            return jsonify({"error": f"Failed to fetch {key.replace('_', ' ')}"}), 500
        following = (
            {"page": page + 1}
            if data["has_more"] and page < BROWSE_MORE_MAX_PAGE
            else None
        )
        return jsonify(
            {
                "results": [
                    {
                        **item,
                        "poster_url": media.proxy_image(item.get("poster_url", "")),
                    }
                    for item in data["results"]
                ],
                "next": following,
            }
        )

    view.__name__ = f"browse_{key}"
    return view


def _kinox_popular_row():
    # The row shows the top of the list "Load more" serves whole, one read for both
    results = _cached("kinox_popular_all", fetch_kinox_popular_movies)
    return None if results is None else results[:30]


_BROWSE_MORE_VIEWS = tuple(
    (path, _browse_more_only(view))
    for path, view in (
        (
            "/popular-series/all",
            _make_browse_view("popular_series_all", fetch_all_popular_series),
        ),
        (
            "/filmpalast-movies/more",
            _make_paged_view(
                "filmpalast_movies_more",
                lambda page: fetch_filmpalast_list("new", page),
            ),
        ),
        (
            "/filmpalast-top",
            _make_browse_view("filmpalast_top", fetch_filmpalast_top_movies),
        ),
        (
            "/filmpalast-top/more",
            _make_paged_view(
                "filmpalast_top_more",
                lambda page: fetch_filmpalast_list("top", page),
            ),
        ),
        ("/filmo-movies/more", _make_paged_view("filmo_movies_more", fetch_filmo_page)),
        ("/kinox-popular", _make_browse_view("kinox_popular", _kinox_popular_row)),
        (
            "/kinox-popular/all",
            _make_browse_view("kinox_popular_all", fetch_kinox_popular_movies),
        ),
    )
)
