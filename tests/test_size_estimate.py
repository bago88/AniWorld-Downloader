import pytest

from aniworld.models.common import hls
from aniworld.web import size_estimate

MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=854x480
low.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1920x1080
high.m3u8
"""


def media_playlist(count, seconds=6):
    lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:6"]
    for index in range(count):
        lines += [f"#EXTINF:{seconds}.0,", f"seg{index}.ts"]
    return "\n".join(lines + ["#EXT-X-ENDLIST"])


@pytest.fixture
def stream(monkeypatch):
    pages = {}
    sizes = {}
    monkeypatch.setattr(hls, "_fetch_text", lambda url, headers: pages[url])
    monkeypatch.setattr(hls, "segment_size", lambda session, url, headers: sizes.get(url))
    monkeypatch.setattr(hls, "_session", lambda: None)
    return pages, sizes


def test_the_best_variant_is_measured_from_sampled_segments(stream):
    pages, sizes = stream
    pages["https://h/master.m3u8"] = MASTER
    pages["https://h/high.m3u8"] = media_playlist(100)
    sizes.update({f"https://h/seg{index}.ts": 2_000_000 for index in range(100)})
    assert size_estimate.stream_size("https://h/master.m3u8", {}) == (200_000_000, 1080)


def test_without_segment_sizes_the_bandwidth_times_the_runtime_counts(stream):
    pages, _ = stream
    pages["https://h/master.m3u8"] = MASTER
    pages["https://h/high.m3u8"] = media_playlist(100)
    # 3 Mbit/s for 600 seconds
    assert size_estimate.stream_size("https://h/master.m3u8", {}) == (225_000_000, 1080)


def test_a_short_playlist_adds_up_every_segment(stream):
    pages, sizes = stream
    pages["https://h/only.m3u8"] = media_playlist(3)
    sizes.update({"https://h/seg0.ts": 1, "https://h/seg1.ts": 2, "https://h/seg2.ts": 3})
    assert size_estimate.stream_size("https://h/only.m3u8", {}) == (6, None)


def test_a_direct_file_names_its_length(stream):
    _, sizes = stream
    sizes["https://h/film.mp4"] = 1234
    assert size_estimate.stream_size("https://h/film.mp4", {}) == (1234, None)


def test_an_estimate_is_kept_for_the_same_episode(monkeypatch):
    from aniworld.models.common import common
    from aniworld import providers

    calls = []

    class Episode:
        def __init__(self, **kwargs):
            pass

    class Provider:
        episode_cls = Episode

    monkeypatch.setattr(providers, "resolve_provider", lambda url: Provider)
    monkeypatch.setattr(
        common, "_resolve_stream_url_with_fallback", lambda episode, name: ("https://h/f.mp4", "VOE")
    )
    monkeypatch.setattr(size_estimate, "stream_size", lambda url, headers: calls.append(url) or (99, 720))
    size_estimate._cache.clear()
    first = size_estimate.estimate("https://aniworld.to/anime/stream/x/staffel-1/episode-1", "German Sub", "VOE")
    second = size_estimate.estimate("https://aniworld.to/anime/stream/x/staffel-1/episode-1", "German Sub", "VOE")
    assert first == second == {"bytes": 99, "height": 720, "provider": "VOE"}
    assert len(calls) == 1


def test_no_size_is_an_error(monkeypatch):
    from aniworld.models.common import common
    from aniworld import providers

    class Provider:
        episode_cls = staticmethod(lambda **kwargs: None)

    monkeypatch.setattr(providers, "resolve_provider", lambda url: Provider)
    monkeypatch.setattr(
        common, "_resolve_stream_url_with_fallback", lambda episode, name: ("https://h/f.mp4", "VOE")
    )
    monkeypatch.setattr(size_estimate, "stream_size", lambda url, headers: (None, None))
    size_estimate._cache.clear()
    with pytest.raises(size_estimate.SizeError):
        size_estimate.estimate("https://aniworld.to/anime/stream/y/staffel-1/episode-1", "German Sub", "VOE")


def test_the_endpoint_is_off_unless_enabled(monkeypatch):
    from aniworld.web.app import create_app

    monkeypatch.delenv("ANIWORLD_SIZE_ESTIMATE", raising=False)
    app = create_app()
    app.config["TESTING"] = True
    response = app.test_client().get("/api/download-size?url=x")
    assert response.status_code in (401, 403, 404)
