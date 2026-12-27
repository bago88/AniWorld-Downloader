"""HTML pages."""

import platform
from pathlib import Path
from urllib.parse import urlparse

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    render_template,
    request,
    send_from_directory,
)

from ...config import ANIWORLD_CONFIG_DIR, LANG_LABELS
from ...logger import get_logger
from ...providers import normalize_url, resolve_provider
from .. import paths, settings_store, sitesearch, theming
from ..media import PROVIDER_SITES, WORKING_PROVIDERS

bp = Blueprint("pages", __name__)
logger = get_logger(__name__)

MAX_SERIES_LINK_LENGTH = 2048

# Language options per site. AniWorld and SerienStream are the only ones with subs.
STO_LANGUAGES = {"1": "German Dub", "3": "German Sub", "2": "English Dub"}
MEGAKINO_LANGUAGES = {"1": "German Dub"}


@bp.route("/favicon.ico")
def favicon():
    return send_from_directory(
        Path(current_app.root_path) / "static", "favicon.png", mimetype="image/png"
    )


@bp.route("/custom.css")
def custom_css():
    """The instance wide theme, served as its own stylesheet.

    Not linked from the login or setup pages, so a theme can never restyle the
    form people type their password into.
    """
    return _themed_response(theming.read(), "text/css")


@bp.route("/custom.frag")
def custom_shader():
    """The theme's fragment shader. GLSL only, never executed on the server."""
    return _themed_response(theming.read_shader(), "text/plain")


def _themed_response(text, mimetype):
    response = Response(text, mimetype=mimetype)
    # The link carries a content hash, so a cached copy is always the right one
    # and a save shows up immediately under a new URL.
    response.headers["Cache-Control"] = (
        "public, max-age=31536000, immutable" if text else "no-store"
    )
    return response


@bp.route("/")
def index():
    return render_template(
        "index.html",
        lang_labels=LANG_LABELS,
        sto_lang_labels=STO_LANGUAGES,
        megakino_lang_labels=MEGAKINO_LANGUAGES,
        supported_providers=WORKING_PROVIDERS,
        default_language=settings_store.default_language(),
        anime_language=settings_store.anime_language(),
        show_all_languages=settings_store.show_all_languages(),
        english_sub_disabled=settings_store.english_sub_disabled(),
        sites=settings_store.enabled_sites(),
        genre_sites=sitesearch.GENRE_SITES,
        linked_series=_linked_series(),
    )


def _linked_series():
    """The series a queue title link asks to open, as {"url", "site"}, or None."""
    raw = request.args.get("series")
    links_on = (
        settings_store.queue_title_link_enabled()
        or settings_store.missing_page_enabled()
        or settings_store.recommendations_enabled()
    )
    if raw is None or not links_on:
        return None
    try:
        linked = series_link_target(raw)
    except ValueError as exc:
        logger.warning("Series link rejected (%s): %r", exc, raw[:200])
        return None
    logger.info("Series opened from queue link: %s", linked["url"])
    return linked


def series_link_target(raw):
    """Check a ?series= value and return the URL with the home page tab it opens in.

    Only URLs of a supported site that is switched on get through, so the
    parameter cannot be used to point the page anywhere else.
    """
    url = raw.strip()
    if not url:
        raise ValueError("empty URL")
    if len(url) > MAX_SERIES_LINK_LENGTH:
        raise ValueError("URL too long")
    if any(char.isspace() or ord(char) < 32 for char in url):
        raise ValueError("URL contains whitespace or control characters")

    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("not an http(s) URL")
    if "@" in parsed.netloc:
        raise ValueError("URL carries credentials")

    url = normalize_url(url)
    try:
        site = PROVIDER_SITES.get(resolve_provider(url).name)
    except ValueError:
        site = None
    if site is None:
        raise ValueError("unsupported site")
    if not settings_store.enabled_sites().get(site):
        raise ValueError(f"site {site} is switched off")
    return {"url": url, "site": site}


@bp.route("/queue")
def queue():
    return render_template(
        "queue.html",
        move_ends=settings_store.queue_move_ends_enabled(),
        download_controls=settings_store.download_controls_enabled(),
        queue_eta=settings_store.queue_eta_enabled(),
    )


@bp.route("/library")
def library():
    if not settings_store.library_enabled():
        abort(404)
    return render_template(
        "library.html", library_storage=settings_store.library_storage_enabled()
    )


@bp.route("/missing")
def missing():
    if not settings_store.missing_page_enabled():
        abort(404)
    return render_template("missing.html")


@bp.route("/recommendations")
def recommendations():
    if not settings_store.recommendations_enabled():
        abort(404)
    return render_template(
        "recommendations.html",
        english_sub_disabled=settings_store.english_sub_disabled(),
    )


# Where the quality page searches for a better copy of a film
MOVIE_SEARCH_SITES = ("filmpalast", "megakino", "moflix", "kinox", "filmo")


@bp.route("/quality")
def quality():
    if not settings_store.quality_page_enabled():
        abort(404)
    sites = settings_store.enabled_sites()
    movie_site = next((site for site in MOVIE_SEARCH_SITES if sites.get(site)), None)
    return render_template("quality.html", movie_search_site=movie_site)


@bp.route("/autosync")
def autosync():
    if not settings_store.autosync_enabled():
        abort(404)
    return render_template(
        "autosync.html", lang_separation=paths.lang_separation_enabled()
    )


@bp.route("/settings")
def settings():
    return render_template("settings.html", env_path=_display_env_path())


def _display_env_path():
    """Show the .env location, shortened to ~/ where that makes sense."""
    env_path = ANIWORLD_CONFIG_DIR / ".env"
    if platform.system() == "Windows":
        return str(env_path)
    try:
        return f"~/{env_path.relative_to(Path.home())}"
    except ValueError:
        return str(env_path)
