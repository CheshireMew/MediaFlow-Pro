from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from mediaflow.infrastructure.storage_policy import (
    PROXY_AUDIO_BITRATE,
    PROXY_VIDEO_MAX_BITRATE,
)


def estimate_video_cache_bytes(
    width: int,
    height: int,
    frame_count: int,
    *,
    concurrent_copies: int = 2,
) -> int:
    values = (width, height, frame_count, concurrent_copies)
    if any(type(value) is not int or value <= 0 for value in values):
        raise ValueError("Video cache estimates require positive integer dimensions and counts")
    # Four BGRA bytes per pixel plus an equal allowance for lossless coding,
    # container/index data and partial/final coexistence. Do not assume that
    # compressed video will be smaller than its decoded pixels.
    return max(64 * 1024**2, width * height * frame_count * 8 * concurrent_copies)


def estimate_proxy_peak_bytes(
    duration_seconds: float,
    *,
    output_count: int = 1,
) -> int | None:
    if duration_seconds <= 0 or output_count <= 0:
        return None
    encoded = duration_seconds * (PROXY_VIDEO_MAX_BITRATE + PROXY_AUDIO_BITRATE) / 8
    container_headroom = encoded * 1.15
    return max(64 * 1024**2, int(container_headroom * output_count))


DOWNLOAD_WORKING_RESERVE_BYTES = 64 * 1024**2


def _positive_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


def _selected_download_payload_bytes(
    info: Mapping[str, Any],
    duration_seconds: float | None = None,
) -> int | None:
    duration = _positive_number(info.get("duration")) or duration_seconds
    # The parent may contain the aggregate bitrate/size as well. Count only
    # the selected component streams, never all available formats or both.
    selected = info.get("requested_formats")
    if selected:
        total = 0
        for item in selected:
            component_size = _selected_download_payload_bytes(item, duration)
            if component_size is None:
                return None
            total += component_size
        return total
    size = _positive_number(info.get("filesize"))
    if size is not None:
        return math.ceil(size)
    approximate = _positive_number(info.get("filesize_approx"))
    if approximate is not None:
        return math.ceil(approximate * 1.15)
    bitrate = _positive_number(info.get("tbr"))
    if bitrate is None:
        rates = [_positive_number(info.get(key)) for key in ("vbr", "abr")]
        bitrate = sum(rate for rate in rates if rate is not None) or None
    if bitrate is None or duration is None:
        return None
    # yt-dlp reports kb/s. A measured bitrate remains approximate, so reserve
    # 25% for variable bitrate rather than inventing a rate from resolution.
    return math.ceil(duration * bitrate * 1000 / 8 * 1.25)


def estimate_download_peak_bytes(info: Mapping[str, Any]) -> int | None:
    """Estimate only yt-dlp's selected media, before any payload is written.

    At most the input stream(s) and one remux/fixup output coexist. Publishing
    and failure archival rename on the same volume; they do not add copies.
    Five percent covers container growth, plus a small fixed working reserve.
    Unknown component sizes stay unknown and are guarded during transfer.
    """
    if info.get("entries") is not None:
        retained = 0
        peak = 0
        for entry in info["entries"]:
            if entry is None:
                continue
            payload = _selected_download_payload_bytes(entry)
            entry_peak = estimate_download_peak_bytes(entry)
            if payload is None or entry_peak is None:
                return None
            peak = max(peak, retained + entry_peak)
            retained += math.ceil(payload * 1.05)
        return peak or None
    payload = _selected_download_payload_bytes(info)
    if payload is None:
        return None
    return math.ceil(payload * 2.05) + DOWNLOAD_WORKING_RESERVE_BYTES


def estimate_pcm_audio_peak_bytes(
    duration_seconds: float,
    *,
    sample_rate: int,
    channels: int = 1,
    concurrent_copies: int = 2,
) -> int | None:
    if duration_seconds <= 0 or sample_rate <= 0 or channels <= 0 or concurrent_copies <= 0:
        return None
    return max(
        16 * 1024**2,
        int(duration_seconds * sample_rate * channels * 2 * concurrent_copies),
    )
