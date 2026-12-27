"""Reading and writing the web UI settings.

Settings live in environment variables. Most are session-only: they apply to the
running process and reset on restart unless the user puts them in their .env.
The Discord bot and webhook keys are the exception, a token or a webhook that
vanished on restart would be useless, so those are written through to the .env.
"""

import math
import os

import niquests as requests

from ..config import (
    ANIWORLD_CONFIG_DIR,
    LANG_LABELS,
    get_provider_fallback_order,
    parse_provider_order,
)
from ..env import quote_env_value
from ..logger import get_logger
from ..models.common import download_control
from ..models.common.hls import MAX_CONCURRENCY, get_concurrency
from ..models.common.naming import (
    naming_extension,
    split_template_extension,
    unquote_template,
)
from . import jellyfin, paths, schedule, webhook
from .media import SITE_KEYS, SITE_LABELS, SITES_OFF_BY_DEFAULT, WORKING_PROVIDERS
from .worker import MAX_PARALLEL_EPISODES, parallel_episode_count

logger = get_logger(__name__)

UI_LANGUAGES = ("en", "de")
OUTPUT_FORMATS = ("mkv", "mp4")

# How Auto-Sync decides when to run: every so often, or at fixed times
AUTOSYNC_MODES = ("interval", "cron")
DEFAULT_AUTOSYNC_INTERVAL_SECONDS = 24 * 60 * 60
DEFAULT_AUTOSYNC_CRON = "0 3 * * *"

DISCORD_MODES = ("standard", "advanced")
DISCORD_LANGUAGES = ("en", "de")

# Sent instead of the real token so it never leaves the server.
SECRET_PLACEHOLDER = "•" * 8

DISCORD_KEYS = {
    "enabled": "ANIWORLD_DISCORD_BOT_ENABLED",
    "token": "ANIWORLD_DISCORD_TOKEN",
    "owner_id": "ANIWORLD_DISCORD_OWNER_ID",
    "mode": "ANIWORLD_DISCORD_MODE",
    "request_role_id": "ANIWORLD_DISCORD_REQUEST_ROLE_ID",
    "guild_id": "ANIWORLD_DISCORD_GUILD_ID",
    "language": "ANIWORLD_DISCORD_LANGUAGE",
    "announce_channel_id": "ANIWORLD_DISCORD_ANNOUNCE_CHANNEL_ID",
}

WEBHOOK_KEYS = {
    "url": "ANIWORLD_WEBHOOK_URL",
    "method": "ANIWORLD_WEBHOOK_METHOD",
    "headers": "ANIWORLD_WEBHOOK_HEADERS",
    "body": "ANIWORLD_WEBHOOK_BODY",
}

JELLYFIN_KEYS = {
    "url": "ANIWORLD_JELLYFIN_URL",
    "api_key": "ANIWORLD_JELLYFIN_API_KEY",
    "user": "ANIWORLD_JELLYFIN_USER",
    "path_map": "ANIWORLD_JELLYFIN_PATH_MAP",
}

_IP_LOOKUP_URLS = (
    "https://api.ipify.org?format=json",
    "https://ifconfig.me/all.json",
)


class SettingsError(ValueError):
    """Raised for an invalid settings payload."""


def _flag(key, default="0"):
    return os.environ.get(key, default) == "1"


def ui_language():
    lang = os.environ.get("ANIWORLD_UI_LANGUAGE", "en").lower()
    return lang if lang in UI_LANGUAGES else "en"


def library_enabled():
    return _flag("ANIWORLD_ENABLE_LIBRARY", "1")


def library_storage_enabled():
    """Show free and used space of the download disks on the Library page."""
    return _flag("ANIWORLD_LIBRARY_STORAGE")


def autosync_enabled():
    return _flag("ANIWORLD_ENABLE_AUTOSYNC")


def autosync_new_only():
    """Queue only the episodes from the feed instead of filling the gaps.

    Off by default so upgrading does not silently change what AutoSync does.
    """
    return _flag("ANIWORLD_AUTOSYNC_NEW_ONLY")


def autosync_sto():
    """Also check serienstream.to's newest episodes. Off by default, see above."""
    return _flag("ANIWORLD_AUTOSYNC_STO")


# ---------------------------------------------------------------------------
# When Auto-Sync runs
#
# A broken value in the environment must never take the worker down with it, so
# every reader below falls back to the default and says so in the log. The
# settings page rejects bad input up front, this is for a hand-edited .env.
# ---------------------------------------------------------------------------
def autosync_mode():
    mode = os.environ.get("ANIWORLD_AUTOSYNC_MODE", "").strip().lower()
    return mode if mode in AUTOSYNC_MODES else "interval"


def autosync_interval_seconds():
    """Seconds between two runs in interval mode."""
    raw = os.environ.get("ANIWORLD_AUTOSYNC_INTERVAL", "").strip()
    if not raw:
        return DEFAULT_AUTOSYNC_INTERVAL_SECONDS
    try:
        return schedule.parse_interval(raw)
    except schedule.ScheduleError as exc:
        logger.warning("Ignoring ANIWORLD_AUTOSYNC_INTERVAL=%r: %s", raw, exc)
        return DEFAULT_AUTOSYNC_INTERVAL_SECONDS


def autosync_interval():
    """The same interval written the way it is stored, e.g. "24h"."""
    return schedule.format_interval(autosync_interval_seconds())


def autosync_cron():
    """The cron expression for fixed times, normalised."""
    raw = os.environ.get("ANIWORLD_AUTOSYNC_CRON", "").strip()
    if not raw:
        return DEFAULT_AUTOSYNC_CRON
    try:
        return schedule.parse(raw).expression
    except schedule.ScheduleError as exc:
        logger.warning("Ignoring ANIWORLD_AUTOSYNC_CRON=%r: %s", raw, exc)
        return DEFAULT_AUTOSYNC_CRON


def autosync_cron_schedule():
    """Parsed fixed times, or None when Auto-Sync runs on an interval."""
    if autosync_mode() != "cron":
        return None
    return schedule.parse(autosync_cron())


def autosync_schedule_description(language=None):
    """One line for the UI: "Every day at 22:00", "Every 6 hours"."""
    language = language or ui_language()
    fixed = autosync_cron_schedule()
    if fixed is not None:
        return fixed.describe(language)
    return schedule.describe_interval(autosync_interval_seconds(), language)


# ---------------------------------------------------------------------------
# Sites
#
# Every site can be switched off, which takes its tab off the home page along
# with the rows it fills there. Some sites start off (see media.py), the
# rest start on, and all of them follow the same ANIWORLD_ENABLE_<SITE> name.
# ---------------------------------------------------------------------------
def site_env_key(site):
    return f"ANIWORLD_ENABLE_{site.upper()}"


def site_enabled(site):
    if site not in SITE_KEYS:
        return False
    return _flag(site_env_key(site), "0" if site in SITES_OFF_BY_DEFAULT else "1")


def enabled_sites():
    """{site key: on or off} for every site there is."""
    return {site: site_enabled(site) for site in SITE_KEYS}


def htv_enabled():
    return site_enabled("htv")


def burningseries_enabled():
    """Off by default: the site is geo-blocked and behind Google reCAPTCHA."""
    return site_enabled("burningseries")


def kinox_enabled():
    """Off by default: every download needs a captcha solved by hand."""
    return site_enabled("kinox")


def english_sub_disabled():
    return _flag("ANIWORLD_DISABLE_ENGLISH_SUB")


def show_all_languages():
    """Offer every language in the download dialog, not only the probed ones.

    The probe only looks at the first episode, so a language a later episode
    adds would otherwise never become selectable.
    """
    return _flag("ANIWORLD_SHOW_ALL_LANGUAGES")


def download_widget_enabled():
    """A floating card with the running download's progress on every page."""
    return _flag("ANIWORLD_DOWNLOAD_WIDGET")


def queue_title_link_enabled():
    """Queue titles link back to the series on the home page."""
    return _flag("ANIWORLD_QUEUE_TITLE_LINK")


def browse_more_enabled():
    """A "Load more" button under the popular animes on the home page."""
    return _flag("ANIWORLD_BROWSE_MORE")


def movie_fallback_enabled():
    """A film that failed on every hoster is queued again from another film site."""
    return _flag("ANIWORLD_MOVIE_FALLBACK")


def size_estimate_enabled():
    """A button on a title page that estimates the download size per season."""
    return _flag("ANIWORLD_SIZE_ESTIMATE")


def imdb_match_enabled():
    """Home page titles count as owned by the IMDb id on their series page."""
    return _flag("ANIWORLD_IMDB_MATCH")


def queue_move_ends_enabled():
    """Queued items get buttons that move them straight to the top or bottom."""
    return _flag("ANIWORLD_QUEUE_MOVE_ENDS")


def download_controls_enabled():
    """A pause button for all downloads and a cap on their combined rate."""
    return download_control.download_controls_enabled()


def max_download_rate_setting():
    """The cap as stored, in MB/s, also while the controls are switched off."""
    try:
        return download_control.parse_rate(
            os.environ.get("ANIWORLD_MAX_DOWNLOAD_RATE", "")
        )
    except ValueError:
        return 0.0


def missing_page_enabled():
    """A page listing library series with released episodes not on disk yet."""
    return _flag("ANIWORLD_MISSING_PAGE")


def missing_auto_scan_enabled():
    """Check due series of the missing page in the background, page open or not."""
    return _flag("ANIWORLD_MISSING_AUTO_SCAN")


def watchlist_enabled():
    """Series put on a watchlist are queued once their first episode is out."""
    return _flag("ANIWORLD_WATCHLIST")


def recommendations_enabled():
    """A page suggesting AniWorld anime that are not in the library yet."""
    return _flag("ANIWORLD_RECOMMENDATIONS")


def jellyfin_enabled():
    """Tell Jellyfin about finished folders and read watched progress from it."""
    return jellyfin.enabled()


def quality_page_enabled():
    """A page listing library videos below a resolution, with better copies to fetch."""
    return _flag("ANIWORLD_QUALITY_PAGE")


QUALITY_MIN_HEIGHT = 720
QUALITY_HEIGHT_RANGE = (144, 4320)


def quality_min_height():
    """Videos lower than this many lines show up on the quality page."""
    try:
        height = int(os.environ.get("ANIWORLD_QUALITY_MIN_HEIGHT", ""))
    except ValueError:
        return QUALITY_MIN_HEIGHT
    low, high = QUALITY_HEIGHT_RANGE
    return min(max(height, low), high)


MISSING_RECHECK_DAYS = 7


def missing_recheck_days():
    """Days after which a series on the missing page is asked again (1-60)."""
    try:
        days = float(os.environ.get("ANIWORLD_MISSING_RECHECK_DAYS", ""))
    except ValueError:
        return MISSING_RECHECK_DAYS
    if math.isnan(days):
        return MISSING_RECHECK_DAYS
    return min(max(days, 1), 60)


def download_size_enabled():
    """Loaded and projected size next to a running download's speed."""
    return _flag("ANIWORLD_SHOW_DOWNLOAD_SIZE")


def queue_eta_enabled():
    """Estimated time left for the running item and the whole queue."""
    return _flag("ANIWORLD_QUEUE_ETA")


def default_language():
    language = os.environ.get("ANIWORLD_LANGUAGE", "German Dub")
    return language if language in LANG_LABELS.values() else "German Dub"


def anime_language_setting():
    """The language chosen for anime, or "" to use the default language."""
    language = os.environ.get("ANIWORLD_ANIME_LANGUAGE", "")
    return language if language in LANG_LABELS.values() else ""


def anime_language():
    """Preselected for AniWorld and for titles a site files under Anime."""
    return anime_language_setting() or default_language()


# ---------------------------------------------------------------------------
# Naming template (drives the output container)
# ---------------------------------------------------------------------------
def _naming_template():
    from ..config import NAMING_TEMPLATE

    return os.environ.get("ANIWORLD_NAMING_TEMPLATE", NAMING_TEMPLATE)


def output_format():
    """Container implied by the naming template's file extension."""
    return naming_extension().lower()


def _template_with_extension(extension):
    raw = _naming_template()
    template = unquote_template(raw)
    stem, _ = split_template_extension(template)
    rebuilt = f"{stem}.{extension}"
    return f"{raw[0]}{rebuilt}{raw[-1]}" if raw != template else rebuilt


# ---------------------------------------------------------------------------
# Where a download lands
#
# Not a second implementation of the naming rules: the episode path is built by
# the downloader itself, a real AniworldEpisode handed a stand-in series, so the
# box on the settings page cannot say one thing while the disk gets another.
#
# The stand-in carries what a real page gives, which is why the title is the
# whole cleaned title and the year is a range rather than one year.
#
# Movies never go through the naming template. Every movie site writes
# "Title (Year)", inside a folder of the same name unless that is switched off,
# and takes only the file extension from the template.
# ---------------------------------------------------------------------------
_PREVIEW_URL = (
    "https://aniworld.to/anime/stream/konosuba-gods-blessing-on-this-wonderful-world"
    "/staffel-1/episode-3"
)
_PREVIEW_TITLE = "KonoSuba God\u2019s blessing on this wonderful world!"
_PREVIEW_YEARS = "2016-2025"
_PREVIEW_IMDB = "tt5370118"
_PREVIEW_RESOLUTION = "1080p"
_PREVIEW_MOVIE = ("Your Name", "2016")


def _preview_episode(root, language):
    """A real episode object, built without touching the network."""
    from types import SimpleNamespace

    from ..models.aniworld_to.episode import AniworldEpisode

    episode = AniworldEpisode(
        url=_PREVIEW_URL,
        series=SimpleNamespace(
            title_cleaned=_PREVIEW_TITLE,
            release_year=_PREVIEW_YEARS,
            imdb=_PREVIEW_IMDB,
        ),
        season=SimpleNamespace(season_number=1),
        episode_number=3,
        title_en="",
        selected_path=str(root),
        selected_language=language,
    )
    # What the downloader sets once it has probed the finished file, so a
    # template using {resolution} previews the name the file ends up with
    episode._resolution = _PREVIEW_RESOLUTION
    return episode


def preview_paths(download_path=None):
    """The full path a movie and an episode would be written to."""
    from ..models.common.common import movie_folder_enabled

    root = (
        paths.expand(download_path) if download_path else paths.default_download_path()
    )
    language = default_language()
    if paths.lang_separation_enabled():
        root = root / paths.lang_folder_for(language)

    try:
        episode = _preview_episode(root, language)
        episode_path = str(episode._episode_path)
        extension = episode._file_extension
    except KeyError as exc:
        # The downloader raises the same way on the first download, so saying
        # it here is the whole point of having a preview
        return {
            "error": f"The naming template uses {{{exc.args[0]}}}, "
            "which is not one of the placeholders a download can fill in"
        }
    except Exception as exc:
        # A preview must never take the settings page down with it
        logger.warning("Could not work out the download path preview: %s", exc)
        return {"error": "Could not work this out from the naming template"}

    title, year = _PREVIEW_MOVIE
    movie_name = f"{title} ({year})"
    folder = root / movie_name if movie_folder_enabled() else root
    return {
        "episode": episode_path,
        "movie": str(folder / f"{movie_name}.{extension}"),
    }


# ---------------------------------------------------------------------------
# Discord
# ---------------------------------------------------------------------------
def discord_settings():
    return {
        "enabled": _flag(DISCORD_KEYS["enabled"]),
        "token_set": bool(os.environ.get(DISCORD_KEYS["token"], "").strip()),
        "owner_id": os.environ.get(DISCORD_KEYS["owner_id"], ""),
        "mode": os.environ.get(DISCORD_KEYS["mode"], "standard"),
        "request_role_id": os.environ.get(DISCORD_KEYS["request_role_id"], ""),
        "guild_id": os.environ.get(DISCORD_KEYS["guild_id"], ""),
        "language": os.environ.get(DISCORD_KEYS["language"], "en"),
        "announce_channel_id": os.environ.get(DISCORD_KEYS["announce_channel_id"], ""),
    }


def _collect_discord(payload, updates):
    if not isinstance(payload, dict):
        raise SettingsError("discord must be an object")

    if "enabled" in payload:
        updates[DISCORD_KEYS["enabled"]] = _one_or_zero(payload["enabled"])

    if "token" in payload:
        token = str(payload["token"]).strip()
        # The UI echoes the placeholder back when the field was left alone
        if token != SECRET_PLACEHOLDER:
            updates[DISCORD_KEYS["token"]] = token

    if "mode" in payload:
        mode = str(payload["mode"]).strip().lower()
        if mode not in DISCORD_MODES:
            raise SettingsError(f"Invalid discord mode: {mode}")
        updates[DISCORD_KEYS["mode"]] = mode

    if "language" in payload:
        language = str(payload["language"]).strip().lower()
        if language not in DISCORD_LANGUAGES:
            raise SettingsError(f"Invalid discord language: {language}")
        updates[DISCORD_KEYS["language"]] = language

    for field in ("owner_id", "request_role_id", "guild_id", "announce_channel_id"):
        if field in payload:
            value = str(payload[field]).strip()
            if value and not value.isdigit():
                raise SettingsError(f"Invalid discord {field}: must be a numeric ID")
            updates[DISCORD_KEYS[field]] = value


def _persist(updates, keys, what, quote=False):
    """Write the given group's keys from `updates` through to the .env."""
    subset = {k: v for k, v in updates.items() if k in set(keys.values())}
    if not subset:
        return
    if quote:
        subset = {k: quote_env_value(v) for k, v in subset.items()}
    try:
        from ..env import persist_env_values

        persist_env_values(ANIWORLD_CONFIG_DIR / ".env", subset)
    except OSError as exc:
        logger.warning("Could not persist %s settings to .env: %s", what, exc)


# ---------------------------------------------------------------------------
# Webhook
#
# The headers usually hold a token (a Jellyfin API key), so like the Discord
# token they never go back to the browser, the page gets a placeholder. The URL
# is shown as it is: the admin who set it needs to see what it points at.
# ---------------------------------------------------------------------------
def webhook_settings():
    return {
        "url": webhook.webhook_url(),
        "method": webhook.webhook_method(),
        "headers_set": bool(os.environ.get(WEBHOOK_KEYS["headers"], "").strip()),
        "body": webhook.webhook_body(),
        "methods": list(webhook.METHODS),
    }


def _webhook_text(field, value):
    """Refuse what the .env cannot hold: it keeps one value per line."""
    if any(ch in value for ch in "\r\n\0"):
        raise SettingsError(f"The webhook {field} has to fit on one line")
    if "${" in value:
        # python-dotenv expands it on the next start, even inside quotes
        raise SettingsError(
            f"The webhook {field} cannot contain ${{, "
            "the .env would read it as a variable"
        )
    return value


def _collect_webhook(payload, updates):
    if not isinstance(payload, dict):
        raise SettingsError("webhook must be an object")

    if "url" in payload:
        url = _webhook_text("URL", str(payload["url"]).strip())
        if url:
            try:
                webhook.check_url(url)
            except webhook.WebhookError as exc:
                raise SettingsError(str(exc)) from None
        updates[WEBHOOK_KEYS["url"]] = url

    if "method" in payload:
        method = str(payload["method"]).strip().upper()
        if method not in webhook.METHODS:
            raise SettingsError(f"Invalid webhook method: {method}")
        updates[WEBHOOK_KEYS["method"]] = method

    if "headers" in payload:
        headers = str(payload["headers"]).strip()
        # The UI echoes the placeholder back when the field was left alone
        if headers != SECRET_PLACEHOLDER:
            _webhook_text("headers", headers)
            try:
                webhook.parse_headers(headers, strict=True)
            except webhook.WebhookError as exc:
                raise SettingsError(str(exc)) from None
            updates[WEBHOOK_KEYS["headers"]] = headers

    if "body" in payload:
        updates[WEBHOOK_KEYS["body"]] = _webhook_text(
            "body", str(payload["body"]).strip()
        )


# ---------------------------------------------------------------------------
# Jellyfin
#
# The API key is a secret like the webhook headers: it never goes back to the
# browser, the page gets a placeholder. Written through to the .env as well.
# ---------------------------------------------------------------------------
def jellyfin_settings():
    return {
        "url": jellyfin.server_url(),
        "api_key_set": bool(jellyfin.api_key()),
        "user": jellyfin.username(),
        "path_map": jellyfin.path_map_setting(),
    }


def _jellyfin_text(field, value):
    if any(ch in value for ch in "\r\n\0"):
        raise SettingsError(f"The Jellyfin {field} has to fit on one line")
    if "${" in value:
        raise SettingsError(
            f"The Jellyfin {field} cannot contain ${{, "
            "the .env would read it as a variable"
        )
    return value


def _collect_jellyfin(payload, updates):
    if not isinstance(payload, dict):
        raise SettingsError("jellyfin_server must be an object")

    if "url" in payload:
        url = _jellyfin_text("URL", str(payload["url"]).strip().rstrip("/"))
        if url:
            try:
                jellyfin.check_url(url)
            except jellyfin.JellyfinError as exc:
                raise SettingsError(str(exc)) from None
        updates[JELLYFIN_KEYS["url"]] = url

    if "api_key" in payload:
        key = str(payload["api_key"]).strip()
        # The UI echoes the placeholder back when the field was left alone
        if key != SECRET_PLACEHOLDER:
            updates[JELLYFIN_KEYS["api_key"]] = _jellyfin_text("API key", key)

    if "user" in payload:
        updates[JELLYFIN_KEYS["user"]] = _jellyfin_text(
            "user", str(payload["user"]).strip()
        )

    if "path_map" in payload:
        path_map = _jellyfin_text("path mapping", str(payload["path_map"]).strip())
        try:
            jellyfin.parse_path_map(path_map, strict=True)
        except jellyfin.JellyfinError as exc:
            raise SettingsError(str(exc)) from None
        updates[JELLYFIN_KEYS["path_map"]] = path_map


# ---------------------------------------------------------------------------
# Read / write
# ---------------------------------------------------------------------------
HLS_CONCURRENCY_CHOICES = (1, 2, 3, 4, 5, 6, 8, 10, 12, 16, 24, 32)


def hls_concurrency_options():
    """The connection counts offered in the settings, including a custom env value."""
    return sorted(set(HLS_CONCURRENCY_CHOICES) | {get_concurrency()})


def read_settings():
    return {
        "download_path": str(paths.default_download_path()),
        "lang_separation": paths.lang_separation_enabled(),
        "disable_english_sub": english_sub_disabled(),
        "parallel_downloads": _flag("ANIWORLD_PARALLEL_DOWNLOADS"),
        "parallel_episodes": parallel_episode_count(),
        "max_parallel_episodes": MAX_PARALLEL_EPISODES,
        "season_episode_numbers": _flag("ANIWORLD_SEASON_EPISODE_NUMBERS"),
        "show_all_languages": show_all_languages(),
        "smooth_bandwidth": _flag("ANIWORLD_SMOOTH_BANDWIDTH"),
        "download_widget": download_widget_enabled(),
        "queue_title_link": queue_title_link_enabled(),
        "queue_move_ends": queue_move_ends_enabled(),
        "browse_more": browse_more_enabled(),
        "imdb_match": imdb_match_enabled(),
        "movie_fallback": movie_fallback_enabled(),
        "size_estimate": size_estimate_enabled(),
        "default_language": default_language(),
        "anime_language": anime_language_setting(),
        "available_languages": list(LANG_LABELS.values()),
        "download_controls": download_controls_enabled(),
        "max_download_rate": max_download_rate_setting(),
        "missing_page": missing_page_enabled(),
        "missing_auto_scan": missing_auto_scan_enabled(),
        "recommendations": recommendations_enabled(),
        "watchlist": watchlist_enabled(),
        "jellyfin": jellyfin_enabled(),
        "quality_page": quality_page_enabled(),
        "quality_min_height": quality_min_height(),
        "show_download_size": download_size_enabled(),
        "queue_eta": queue_eta_enabled(),
        **{f"enable_{site}": state for site, state in enabled_sites().items()},
        "enable_library": library_enabled(),
        "library_storage": library_storage_enabled(),
        "enable_autosync": autosync_enabled(),
        "autosync_new_only": autosync_new_only(),
        "autosync_sto": autosync_sto(),
        "autosync_mode": autosync_mode(),
        "autosync_interval": autosync_interval(),
        "autosync_interval_seconds": autosync_interval_seconds(),
        "autosync_cron": autosync_cron(),
        "autosync_schedule": autosync_schedule_description(),
        "path_preview": preview_paths(),
        "movie_folder": _flag("ANIWORLD_MOVIE_FOLDER", "1"),
        "parallel_hls": _flag("ANIWORLD_PARALLEL_HLS"),
        "update_folder_years": _flag("ANIWORLD_UPDATE_FOLDER_YEARS"),
        "hls_concurrency": get_concurrency(),
        "hls_concurrency_options": hls_concurrency_options(),
        "ui_language": ui_language(),
        "output_format": output_format(),
        "provider_fallback_order": list(get_provider_fallback_order(WORKING_PROVIDERS)),
        "available_providers": list(WORKING_PROVIDERS),
        "available_ui_languages": list(UI_LANGUAGES),
        "available_output_formats": list(OUTPUT_FORMATS),
        "available_autosync_modes": list(AUTOSYNC_MODES),
        "available_sites": [
            {
                "key": site,
                "label": SITE_LABELS[site],
                "default_on": site not in SITES_OFF_BY_DEFAULT,
            }
            for site in SITE_KEYS
        ],
        "discord": discord_settings(),
        "webhook": webhook_settings(),
        "jellyfin_server": jellyfin_settings(),
    }


_BOOL_SETTINGS = {
    "lang_separation": "ANIWORLD_LANG_SEPARATION",
    "disable_english_sub": "ANIWORLD_DISABLE_ENGLISH_SUB",
    "parallel_downloads": "ANIWORLD_PARALLEL_DOWNLOADS",
    "season_episode_numbers": "ANIWORLD_SEASON_EPISODE_NUMBERS",
    "show_all_languages": "ANIWORLD_SHOW_ALL_LANGUAGES",
    "smooth_bandwidth": "ANIWORLD_SMOOTH_BANDWIDTH",
    "download_widget": "ANIWORLD_DOWNLOAD_WIDGET",
    "queue_title_link": "ANIWORLD_QUEUE_TITLE_LINK",
    "queue_move_ends": "ANIWORLD_QUEUE_MOVE_ENDS",
    "browse_more": "ANIWORLD_BROWSE_MORE",
    "imdb_match": "ANIWORLD_IMDB_MATCH",
    "movie_fallback": "ANIWORLD_MOVIE_FALLBACK",
    "size_estimate": "ANIWORLD_SIZE_ESTIMATE",
    "download_controls": "ANIWORLD_DOWNLOAD_CONTROLS",
    "missing_page": "ANIWORLD_MISSING_PAGE",
    "missing_auto_scan": "ANIWORLD_MISSING_AUTO_SCAN",
    "recommendations": "ANIWORLD_RECOMMENDATIONS",
    "watchlist": "ANIWORLD_WATCHLIST",
    "jellyfin": "ANIWORLD_JELLYFIN",
    "quality_page": "ANIWORLD_QUALITY_PAGE",
    "show_download_size": "ANIWORLD_SHOW_DOWNLOAD_SIZE",
    "queue_eta": "ANIWORLD_QUEUE_ETA",
    "enable_library": "ANIWORLD_ENABLE_LIBRARY",
    "library_storage": "ANIWORLD_LIBRARY_STORAGE",
    "enable_autosync": "ANIWORLD_ENABLE_AUTOSYNC",
    "autosync_new_only": "ANIWORLD_AUTOSYNC_NEW_ONLY",
    "autosync_sto": "ANIWORLD_AUTOSYNC_STO",
    "movie_folder": "ANIWORLD_MOVIE_FOLDER",
    "parallel_hls": "ANIWORLD_PARALLEL_HLS",
    "update_folder_years": "ANIWORLD_UPDATE_FOLDER_YEARS",
    **{f"enable_{site}": site_env_key(site) for site in SITE_KEYS},
}


def _collect_provider_order(raw, updates):
    if isinstance(raw, (list, tuple)):
        requested = [str(item).strip() for item in raw]
    else:
        requested = [item.strip() for item in str(raw).split(",")]
    requested = [item for item in requested if item]

    if not requested:
        raise SettingsError("provider_fallback_order cannot be empty")
    unknown = sorted({p for p in requested if p not in WORKING_PROVIDERS})
    if unknown:
        raise SettingsError(
            "Invalid provider_fallback_order entries: " + ", ".join(unknown)
        )
    if len(set(requested)) != len(requested):
        raise SettingsError("provider_fallback_order contains duplicates")

    updates["ANIWORLD_PROVIDER_FALLBACK_ORDER"] = ",".join(
        parse_provider_order(",".join(requested), allowed_providers=WORKING_PROVIDERS)
    )


def _check_a_site_is_left(data):
    """Refuse the change that would leave the home page with nothing on it.

    Only a payload that touches a site is checked: a .env with everything off
    is the user's business, and must not block every other setting on the page.
    """
    if not any(f"enable_{site}" in data for site in SITE_KEYS):
        return

    wanted = {
        site: bool(data[f"enable_{site}"])
        if f"enable_{site}" in data
        else site_enabled(site)
        for site in SITE_KEYS
    }
    if not any(wanted.values()):
        raise SettingsError("At least one site has to stay enabled")


def _collect_autosync_schedule(data, updates):
    """Validate the Auto-Sync schedule fields, both stored the way they parse."""
    if "autosync_mode" in data:
        mode = str(data["autosync_mode"]).strip().lower()
        if mode not in AUTOSYNC_MODES:
            raise SettingsError(f"Invalid autosync_mode: {mode}")
        updates["ANIWORLD_AUTOSYNC_MODE"] = mode

    if "autosync_interval" in data:
        try:
            seconds = schedule.parse_interval(data["autosync_interval"])
        except schedule.ScheduleError as exc:
            raise SettingsError(str(exc)) from None
        updates["ANIWORLD_AUTOSYNC_INTERVAL"] = schedule.format_interval(seconds)

    if "autosync_cron" in data:
        # Plain language is accepted here and comes back out as cron
        try:
            parsed = schedule.parse(str(data["autosync_cron"]))
        except schedule.ScheduleError as exc:
            raise SettingsError(str(exc)) from None
        updates["ANIWORLD_AUTOSYNC_CRON"] = parsed.expression


def update_settings(data):
    """Apply a settings payload. Raises SettingsError on invalid input.

    Returns True when the Discord config changed, so the caller can restart the bot.
    """
    updates = {}

    if "download_path" in data:
        updates["ANIWORLD_DOWNLOAD_PATH"] = str(data["download_path"]).strip()

    for field, key in _BOOL_SETTINGS.items():
        if field in data:
            updates[key] = _one_or_zero(data[field])

    if "ui_language" in data:
        language = str(data["ui_language"]).strip().lower()
        if language not in UI_LANGUAGES:
            raise SettingsError(f"Invalid ui_language: {language}")
        updates["ANIWORLD_UI_LANGUAGE"] = language

    for field, key in (("default_language", "ANIWORLD_LANGUAGE"), ("anime_language", "ANIWORLD_ANIME_LANGUAGE")):
        if field in data:
            language = str(data[field]).strip()
            allowed = language in LANG_LABELS.values() or (field == "anime_language" and not language)
            if not allowed:
                raise SettingsError(f"Invalid {field}: {language}")
            updates[key] = language

    if "parallel_episodes" in data:
        try:
            count = int(data["parallel_episodes"])
        except (TypeError, ValueError):
            raise SettingsError("Invalid parallel_episodes") from None
        if not 2 <= count <= MAX_PARALLEL_EPISODES:
            raise SettingsError(
                f"parallel_episodes must be between 2 and {MAX_PARALLEL_EPISODES}"
            )
        updates["ANIWORLD_PARALLEL_EPISODES"] = str(count)

    if "hls_concurrency" in data:
        try:
            count = int(data["hls_concurrency"])
        except (TypeError, ValueError):
            raise SettingsError("Invalid hls_concurrency") from None
        if not 1 <= count <= MAX_CONCURRENCY:
            raise SettingsError(
                f"hls_concurrency must be between 1 and {MAX_CONCURRENCY}"
            )
        updates["ANIWORLD_HLS_CONCURRENCY"] = str(count)

    if "quality_min_height" in data:
        try:
            height = int(data["quality_min_height"])
        except (TypeError, ValueError):
            raise SettingsError("Invalid quality_min_height") from None
        low, high = QUALITY_HEIGHT_RANGE
        if not low <= height <= high:
            raise SettingsError(f"quality_min_height must be between {low} and {high}")
        updates["ANIWORLD_QUALITY_MIN_HEIGHT"] = str(height)

    if "max_download_rate" in data:
        try:
            rate = download_control.parse_rate(data["max_download_rate"])
        except ValueError:
            raise SettingsError("Invalid max_download_rate") from None
        updates["ANIWORLD_MAX_DOWNLOAD_RATE"] = _rate_text(rate)

    if "output_format" in data:
        fmt = str(data["output_format"]).strip().lower().lstrip(".")
        if fmt not in OUTPUT_FORMATS:
            raise SettingsError(f"Invalid output_format: {fmt}")
        updates["ANIWORLD_NAMING_TEMPLATE"] = _template_with_extension(fmt)

    if "provider_fallback_order" in data:
        _collect_provider_order(data["provider_fallback_order"], updates)

    _collect_autosync_schedule(data, updates)
    _check_a_site_is_left(data)

    discord_changed = "discord" in data
    if discord_changed:
        _collect_discord(data["discord"], updates)

    if "webhook" in data:
        _collect_webhook(data["webhook"], updates)

    if "jellyfin_server" in data:
        _collect_jellyfin(data["jellyfin_server"], updates)

    rate_before = download_control.max_download_rate()
    for key, value in updates.items():
        os.environ[key] = value
    _after_download_controls_change(rate_before)

    if discord_changed:
        _persist(updates, DISCORD_KEYS, "Discord")
    # Quoted, a header or body is full of spaces, quotes and "#"
    _persist(updates, WEBHOOK_KEYS, "webhook", quote=True)
    _persist(updates, JELLYFIN_KEYS, "Jellyfin", quote=True)
    if any(key in updates for key in (*JELLYFIN_KEYS.values(), "ANIWORLD_JELLYFIN")):
        jellyfin.forget_cache()

    return discord_changed


def _rate_text(rate):
    return f"{rate:g}" if rate else ""


def _after_download_controls_change(rate_before):
    if not download_controls_enabled():
        download_control.download_pause.resume(" (download controls switched off)")
    rate = download_control.max_download_rate()
    if rate != rate_before:
        logger.info("Download rate limit set to %s", download_control.format_rate(rate))


# ---------------------------------------------------------------------------
# Exporting what is running
#
# Most settings live in the environment and go back to their defaults on a
# restart, which is deliberate. This writes out what the instance is using
# right now as a .env, so anyone who wants a setting to stick can save it.
#
# Secrets are left out on purpose. The Discord token is already written to the
# .env by the bot settings themselves, and nothing else here should end up in
# a file that lands in a downloads folder.
# ---------------------------------------------------------------------------
def _env_sections():
    """(heading, [(key, value)]) in the order they should be written."""
    discord = discord_settings()
    return [
        (
            "General",
            [
                ("ANIWORLD_DOWNLOAD_PATH", str(paths.default_download_path())),
                ("ANIWORLD_UI_LANGUAGE", ui_language()),
                ("ANIWORLD_DOWNLOAD_WIDGET", _one_or_zero(download_widget_enabled())),
                (
                    "ANIWORLD_QUEUE_TITLE_LINK",
                    _one_or_zero(queue_title_link_enabled()),
                ),
                (
                    "ANIWORLD_QUEUE_MOVE_ENDS",
                    _one_or_zero(queue_move_ends_enabled()),
                ),
                ("ANIWORLD_BROWSE_MORE", _one_or_zero(browse_more_enabled())),
                ("ANIWORLD_IMDB_MATCH", _one_or_zero(imdb_match_enabled())),
                ("ANIWORLD_MOVIE_FALLBACK", _one_or_zero(movie_fallback_enabled())),
                ("ANIWORLD_SIZE_ESTIMATE", _one_or_zero(size_estimate_enabled())),
                ("ANIWORLD_MISSING_PAGE", _one_or_zero(missing_page_enabled())),
                (
                    "ANIWORLD_MISSING_AUTO_SCAN",
                    _one_or_zero(missing_auto_scan_enabled()),
                ),
                ("ANIWORLD_MISSING_RECHECK_DAYS", f"{missing_recheck_days():g}"),
                (
                    "ANIWORLD_RECOMMENDATIONS",
                    _one_or_zero(recommendations_enabled()),
                ),
                ("ANIWORLD_WATCHLIST", _one_or_zero(watchlist_enabled())),
                ("ANIWORLD_QUALITY_PAGE", _one_or_zero(quality_page_enabled())),
                ("ANIWORLD_QUALITY_MIN_HEIGHT", str(quality_min_height())),
                (
                    "ANIWORLD_DOWNLOAD_CONTROLS",
                    _one_or_zero(download_controls_enabled()),
                ),
                (
                    "ANIWORLD_MAX_DOWNLOAD_RATE",
                    _rate_text(max_download_rate_setting()),
                ),
                (
                    "ANIWORLD_SHOW_DOWNLOAD_SIZE",
                    _one_or_zero(download_size_enabled()),
                ),
                ("ANIWORLD_QUEUE_ETA", _one_or_zero(queue_eta_enabled())),
            ],
        ),
        (
            "Downloads",
            [
                ("ANIWORLD_NAMING_TEMPLATE", _naming_template()),
                ("ANIWORLD_LANGUAGE", default_language()),
                ("ANIWORLD_ANIME_LANGUAGE", anime_language_setting()),
                (
                    "ANIWORLD_PROVIDER_FALLBACK_ORDER",
                    ",".join(get_provider_fallback_order(WORKING_PROVIDERS)),
                ),
                (
                    "ANIWORLD_LANG_SEPARATION",
                    _one_or_zero(paths.lang_separation_enabled()),
                ),
                ("ANIWORLD_DISABLE_ENGLISH_SUB", _one_or_zero(english_sub_disabled())),
                (
                    "ANIWORLD_PARALLEL_DOWNLOADS",
                    _one_or_zero(_flag("ANIWORLD_PARALLEL_DOWNLOADS")),
                ),
                ("ANIWORLD_PARALLEL_EPISODES", str(parallel_episode_count())),
                (
                    "ANIWORLD_SEASON_EPISODE_NUMBERS",
                    _one_or_zero(_flag("ANIWORLD_SEASON_EPISODE_NUMBERS")),
                ),
                ("ANIWORLD_SHOW_ALL_LANGUAGES", _one_or_zero(show_all_languages())),
                (
                    "ANIWORLD_SMOOTH_BANDWIDTH",
                    _one_or_zero(_flag("ANIWORLD_SMOOTH_BANDWIDTH")),
                ),
                (
                    "ANIWORLD_MOVIE_FOLDER",
                    _one_or_zero(_flag("ANIWORLD_MOVIE_FOLDER", "1")),
                ),
                (
                    "ANIWORLD_PARALLEL_HLS",
                    _one_or_zero(_flag("ANIWORLD_PARALLEL_HLS")),
                ),
                (
                    "ANIWORLD_UPDATE_FOLDER_YEARS",
                    _one_or_zero(_flag("ANIWORLD_UPDATE_FOLDER_YEARS")),
                ),
                ("ANIWORLD_HLS_CONCURRENCY", str(get_concurrency())),
            ],
        ),
        (
            "Sites",
            [
                (site_env_key(site), _one_or_zero(state))
                for site, state in enabled_sites().items()
            ],
        ),
        (
            "Library and Auto-Sync",
            [
                ("ANIWORLD_ENABLE_LIBRARY", _one_or_zero(library_enabled())),
                (
                    "ANIWORLD_LIBRARY_STORAGE",
                    _one_or_zero(library_storage_enabled()),
                ),
                ("ANIWORLD_ENABLE_AUTOSYNC", _one_or_zero(autosync_enabled())),
                ("ANIWORLD_AUTOSYNC_NEW_ONLY", _one_or_zero(autosync_new_only())),
                ("ANIWORLD_AUTOSYNC_STO", _one_or_zero(autosync_sto())),
                ("ANIWORLD_AUTOSYNC_MODE", autosync_mode()),
                ("ANIWORLD_AUTOSYNC_INTERVAL", autosync_interval()),
                ("ANIWORLD_AUTOSYNC_CRON", autosync_cron()),
            ],
        ),
        (
            "Discord bot (the token is not exported, it is already in your .env)",
            [
                (DISCORD_KEYS["enabled"], _one_or_zero(discord["enabled"])),
                (DISCORD_KEYS["owner_id"], discord["owner_id"]),
                (DISCORD_KEYS["mode"], discord["mode"]),
                (DISCORD_KEYS["language"], discord["language"]),
                (DISCORD_KEYS["request_role_id"], discord["request_role_id"]),
                (DISCORD_KEYS["guild_id"], discord["guild_id"]),
                (DISCORD_KEYS["announce_channel_id"], discord["announce_channel_id"]),
            ],
        ),
        (
            "Webhook (the URL and headers can hold a token and are not exported)",
            [
                (WEBHOOK_KEYS["method"], webhook.webhook_method()),
                (WEBHOOK_KEYS["body"], webhook.webhook_body()),
            ],
        ),
        (
            "Jellyfin (the API key is not exported, it is already in your .env)",
            [
                ("ANIWORLD_JELLYFIN", _one_or_zero(jellyfin_enabled())),
                (JELLYFIN_KEYS["url"], jellyfin.server_url()),
                (JELLYFIN_KEYS["user"], jellyfin.username()),
                (JELLYFIN_KEYS["path_map"], jellyfin.path_map_setting()),
            ],
        ),
    ]


def _one_or_zero(state):
    return "1" if state else "0"


def _env_value(value):
    """Quote the way the shipped .env.example does, only where it is needed."""
    value = "" if value is None else str(value)
    if value and value[0] in "\"'" and value[-1] == value[0]:
        return value
    if any(ch in value for ch in "\"'\\"):
        # Plain double quotes around a JSON body would end at its first quote
        return quote_env_value(value)
    return f'"{value}"' if any(ch in value for ch in " \t#") else value


def export_env():
    """The running settings as the text of a .env file."""
    lines = [
        "# AniWorld Downloader settings, exported from the web UI.",
        "#",
        "# These are the values this instance is running with right now. Save the",
        "# file as your .env, or copy the lines you want into the one you have, and",
        "# they will be there again after a restart.",
        "#",
        "# Passwords and tokens are deliberately not in here: the Discord bot token,",
        "# the webhook URL and headers, the Jellyfin API key, the OIDC client secret",
        "# and any admin password stay where they are.",
    ]
    for heading, entries in _env_sections():
        lines.append("")
        lines.append(f"# ===== {heading} =====")
        lines.extend(f"{key}={_env_value(value)}" for key, value in entries)
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Public IP lookup (only run when the user presses reveal)
# ---------------------------------------------------------------------------
def fetch_public_ip():
    last_error = None
    for url in _IP_LOOKUP_URLS:
        try:
            response = requests.get(
                url, headers={"User-Agent": "AniWorld Downloader"}, timeout=5
            )
            response.raise_for_status()
            payload = response.json()
            ip = (payload.get("ip") or payload.get("ip_addr") or "").strip()
            if ip:
                return {"ip": ip, "source": url}
            last_error = "No IP address returned by upstream service"
        except requests.RequestException as exc:
            last_error = str(exc)
        except ValueError as exc:
            last_error = f"Invalid response: {exc}"
    raise RuntimeError(last_error or "Failed to resolve public IP")
