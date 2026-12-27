"""How big a download would be, from the stream the hoster offers.

Nothing is downloaded: a direct file names its length, and an HLS stream is
measured from a dozen sampled segments times the segment count. The
downloader copies the stream without re-encoding, so that is the file size.
"""

import re
import threading
import time
from urllib.parse import urljoin

from ..logger import get_logger
from ..models.common import hls

logger = get_logger(__name__)

RESOLUTION = re.compile(r"RESOLUTION=\d+x(\d+)")
EXTINF = re.compile(r"#EXTINF:([\d.]+)")
CACHE_SECONDS = 6 * 3600

_cache = {}
_lock = threading.Lock()


class SizeError(Exception):
    pass


def _media_size(session, url, headers, bandwidth=0):
    """Bytes of one media playlist: sampled segments, else its bandwidth."""
    text = hls._fetch_text(url, headers)
    segments, init_uri = hls._parse_media_playlist(text, url)
    uris = [segment[0] for segment in segments]

    def size_of(uri):
        return hls.segment_size(session, uri, headers)

    average = hls.average_segment_size(uris, size_of)
    if average is None and len(uris) <= hls.SIZE_SAMPLES:
        sizes = [size_of(uri) for uri in uris]
        if all(sizes):
            return sum(sizes)
    if average:
        return int(average * len(uris))
    seconds = sum(float(value) for value in EXTINF.findall(text))
    if bandwidth and seconds:
        return int(bandwidth * seconds / 8)
    return None


def stream_size(stream_url, headers):
    """(bytes, height) of a stream URL; either is None when it cannot tell."""
    headers = hls._default_headers(headers)
    session = hls._session()
    if ".m3u8" not in stream_url.split("?", 1)[0].lower():
        return hls.segment_size(session, stream_url, headers), None
    text = hls._fetch_text(stream_url, headers)
    if "#EXT-X-STREAM-INF" not in text:
        return _media_size(session, stream_url, headers), None
    variants, renditions = hls._parse_master_playlist(text, stream_url)
    if not variants:
        raise SizeError("The stream lists no video.")
    best = hls._best_variant(variants)
    heights = [int(height) for height in RESOLUTION.findall(text)]
    total = _media_size(session, best.uri, headers, best.bandwidth)
    audio = hls._select_audio_rendition(renditions, best.audio_group, "")
    if total and audio:
        total += _media_size(session, urljoin(stream_url, audio.uri), headers) or 0
    return total, max(heights) if heights else None


def estimate(episode_url, language, provider):
    """{"bytes", "height", "provider"} for one episode or film, cached a while."""
    from ..config import PROVIDER_HEADERS_D
    from ..models.common.common import _resolve_stream_url_with_fallback
    from ..providers import resolve_provider
    from . import missing

    key = (episode_url, language, provider)
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_SECONDS:
            return hit[1]
    pacer = missing._pacers.get(missing._site_of(episode_url))
    if pacer:
        pacer.wait()
    episode = resolve_provider(episode_url).episode_cls(
        url=episode_url, selected_language=language, selected_provider=provider
    )
    stream_url, used = _resolve_stream_url_with_fallback(episode, "Size estimate")
    size, height = stream_size(stream_url, PROVIDER_HEADERS_D.get(used, {}))
    if not size:
        raise SizeError("The hoster does not say how big the stream is.")
    result = {"bytes": size, "height": height, "provider": used}
    with _lock:
        _cache[key] = (time.time(), result)
    return result
