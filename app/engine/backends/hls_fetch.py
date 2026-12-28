"""Real segment-level HLS media-playlist downloader.

Fetches the actual per-variant segment list (not the master playlist), one
segment at a time via `HttpStreamClient`, tracking progress in a
`MediaSegmentManifest` so pause/resume is cooperative and exact, just like
the standard engine's `SegmentWorker`. For a live playlist (no
`#EXT-X-ENDLIST`), keeps re-polling the playlist for newly-added segments
until an end marker appears or an optional live-duration cap is reached.
The per-segment fetch/live-poll/concat machinery itself is shared with DASH
(see `segment_fetch.py`) — this module only knows how to read HLS's text
playlist format.
"""

from __future__ import annotations

import threading

from app.domain.downloads.entities.download import Download
from app.domain.downloads.interfaces.progress_reporter import ProgressReporter
from app.domain.downloads.value_objects.headers import HttpHeaders
from app.engine.backends.base import BackendResult
from app.engine.backends.segment_fetch import concat_segments, fetch_segments
from app.engine.media.manifest_parser import ManifestParser
from app.engine.media.media_segment_manifest import (
    MediaSegmentManifest,
    MediaSegmentManifestStorage,
)
from app.engine.media.segment_ref import MediaSegmentRef
from app.infrastructure.networking.http_stream_client import HttpStreamClient


def _fetch_text(url: str, headers: HttpHeaders, http_client: HttpStreamClient) -> str:
    chunks = list(http_client.stream_full(url, headers))
    return b"".join(chunks).decode("utf-8", errors="replace")


def fetch_hls_stream(
    download: Download,
    cancel_event: threading.Event,
    pause_event: threading.Event,
    http_client: HttpStreamClient,
    manifest_storage: MediaSegmentManifestStorage,
    progress_reporter: ProgressReporter | None = None,
    live_cap_seconds: float | None = None,
) -> BackendResult:
    """Fetch an HLS media playlist's segments to disk, then assemble the final file."""
    headers = download.custom_headers
    manifest = manifest_storage.load(download.id)
    if manifest is None:
        content = _fetch_text(download.url.raw, headers, http_client)
        parsed = ManifestParser.parse_hls_media_playlist(content, base_url=download.url.raw)
        manifest = MediaSegmentManifest(
            download_id=str(download.id),
            playlist_url=download.url.raw,
            segments=parsed.segments,
            is_live=parsed.is_live,
        )
        manifest_storage.save(manifest)

    def _refresh() -> tuple[list[MediaSegmentRef], bool]:
        content = _fetch_text(manifest.playlist_url, headers, http_client)
        parsed = ManifestParser.parse_hls_media_playlist(content, base_url=manifest.playlist_url)
        return parsed.segments, parsed.is_live

    result = fetch_segments(
        manifest,
        manifest_storage,
        cancel_event,
        pause_event,
        http_client,
        headers,
        download.id,
        progress_reporter,
        live_cap_seconds,
        _refresh,
    )
    if result is not BackendResult.COMPLETED:
        return result

    ok = concat_segments(manifest, manifest_storage, download.final_path)
    if not ok:
        return BackendResult.CANCELLED
    manifest_storage.cleanup(download.id)
    return BackendResult.COMPLETED
