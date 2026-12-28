"""Shared segment-level fetch/live-poll/concat engine for HLS and DASH.

Both formats reduce to the same shape once parsed into a `MediaSegmentManifest`:
fetch each not-yet-complete segment individually, track progress on disk so
pause/resume is exact, and for a live source keep polling for newly-added
segments until an end marker appears, a duration cap is reached, or the
source stalls. Final assembly (binary concat for fMP4/CMAF, ffmpeg's concat
demuxer for MPEG-TS) is likewise format-agnostic once segments are local
files.
"""

from __future__ import annotations

import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path

from app.domain.downloads.interfaces.progress_reporter import ProgressReporter
from app.domain.downloads.value_objects.headers import HttpHeaders
from app.domain.downloads.value_objects.ids import DownloadId, parse_download_id
from app.domain.downloads.value_objects.progress import DownloadProgress
from app.domain.downloads.value_objects.speed import DownloadSpeed
from app.engine.backends.base import BackendResult
from app.engine.backends.ffmpeg_runner import FFmpegRunner
from app.engine.media.media_segment_manifest import (
    MediaSegmentManifest,
    MediaSegmentManifestStorage,
)
from app.engine.media.segment_ref import MediaSegmentRef
from app.infrastructure.networking.http_stream_client import HttpStreamClient

_LIVE_POLL_INTERVAL_SEC = 2.0
_LIVE_POLL_MAX_EMPTY_ATTEMPTS = 5

RefreshFn = Callable[[], tuple[list[MediaSegmentRef], bool]]


def fetch_segment_body(
    segment: MediaSegmentRef, headers: HttpHeaders, http_client: HttpStreamClient
) -> bytes:
    """Fetch one segment's body: a byte-range GET if addressed that way, else a whole-file GET."""
    if segment.byte_range is not None:
        start, end = segment.byte_range
        chunks = http_client.stream_range(segment.url, start, end, headers)
    else:
        chunks = http_client.stream_full(segment.url, headers)
    return b"".join(chunks)


def merge_new_segments(
    manifest: MediaSegmentManifest, parsed_segments: list[MediaSegmentRef]
) -> bool:
    """Append newly-discovered segments from a live-source refresh.

    Matched by (url, byte_range) identity rather than index, since a fresh
    parse always starts numbering from 0. Returns True if any were added.
    """
    existing = {(s.url, s.byte_range) for s in manifest.segments}
    next_index = max((s.index for s in manifest.segments), default=-1) + 1
    added = False
    for seg in parsed_segments:
        if seg.is_init_segment:
            continue
        key = (seg.url, seg.byte_range)
        if key in existing:
            continue
        manifest.segments.append(
            MediaSegmentRef(
                index=next_index,
                url=seg.url,
                duration_sec=seg.duration_sec,
                byte_range=seg.byte_range,
            )
        )
        existing.add(key)
        next_index += 1
        added = True
    return added


def concat_segments(
    manifest: MediaSegmentManifest,
    manifest_storage: MediaSegmentManifestStorage,
    output_path: Path,
) -> bool:
    """Assemble all completed segments, in order, into `output_path`."""
    download_id = parse_download_id(manifest.download_id)
    completed = [s for s in manifest.segments if s.index in manifest.completed_indices]
    ordered = sorted(completed, key=lambda s: s.index)
    if not ordered:
        return False

    if ordered[0].is_init_segment:
        # fMP4/CMAF segments are valid fragmented-MP4 boxes on their own, so a
        # plain binary concatenation of init + media fragments is a correct,
        # ffmpeg-free assembly (unlike MPEG-TS segments, which need the
        # concat demuxer below).
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "wb") as out:
            for seg in ordered:
                seg_path = manifest_storage.segment_path(download_id, seg.index)
                with open(seg_path, "rb") as part:
                    shutil.copyfileobj(part, out)
        return True

    filelist_path = manifest_storage.get_download_dir(download_id) / "concat_list.txt"
    with open(filelist_path, "w", encoding="utf-8") as f:
        for seg in ordered:
            seg_path = manifest_storage.segment_path(download_id, seg.index)
            escaped = str(seg_path).replace("'", "'\\''")
            f.write(f"file '{escaped}'\n")
    return FFmpegRunner.concat(filelist_path, output_path)


def fetch_segments(
    manifest: MediaSegmentManifest,
    manifest_storage: MediaSegmentManifestStorage,
    cancel_event: threading.Event,
    pause_event: threading.Event,
    http_client: HttpStreamClient,
    headers: HttpHeaders,
    progress_download_id: DownloadId,
    progress_reporter: ProgressReporter | None,
    live_cap_seconds: float | None,
    refresh: RefreshFn,
) -> BackendResult:
    """Fetch all of `manifest`'s pending segments to disk.

    For a live manifest, polls `refresh()` (re-fetch + re-parse the source)
    for newly-added segments until it reports not-live, `live_cap_seconds` is
    reached, or the source stalls (no new segments for several consecutive
    polls). Does not assemble the final file — call `concat_segments()` once
    this returns `COMPLETED`.
    """
    download_id = parse_download_id(manifest.download_id)
    empty_poll_attempts = 0
    while True:
        for segment in manifest.pending_segments():
            if cancel_event.is_set():
                return BackendResult.CANCELLED
            if pause_event.is_set():
                return BackendResult.PAUSED

            body = fetch_segment_body(segment, headers, http_client)
            seg_path = manifest_storage.segment_path(download_id, segment.index)
            seg_path.parent.mkdir(parents=True, exist_ok=True)
            seg_path.write_bytes(body)
            manifest_storage.mark_complete(manifest, segment.index, segment.duration_sec)

            if progress_reporter:
                progress_reporter.report_progress(
                    progress_download_id,
                    DownloadProgress(
                        downloaded_bytes=len(manifest.completed_indices),
                        total_bytes=len(manifest.segments) or None,
                        speed=DownloadSpeed(bytes_per_second=0.0),
                        eta_seconds=None,
                    ),
                )

            if live_cap_seconds is not None and manifest.cumulative_duration_sec >= live_cap_seconds:
                manifest.is_live = False
                break

        if not manifest.is_live:
            break

        if cancel_event.is_set():
            return BackendResult.CANCELLED
        if pause_event.is_set():
            return BackendResult.PAUSED

        new_segments, still_live = refresh()
        added = merge_new_segments(manifest, new_segments)
        if not still_live:
            manifest.is_live = False
        manifest_storage.save(manifest)

        if not manifest.is_live:
            continue
        if added:
            empty_poll_attempts = 0
            continue
        empty_poll_attempts += 1
        if empty_poll_attempts >= _LIVE_POLL_MAX_EMPTY_ATTEMPTS:
            # The live source has stopped producing new segments; stop
            # waiting rather than polling forever.
            break
        time.sleep(_LIVE_POLL_INTERVAL_SEC)

    return BackendResult.COMPLETED
