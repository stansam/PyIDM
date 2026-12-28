"""Resumable single-URL progressive fetch shared by backends that need one
(currently `MuxBackend`), reusing the standard engine's `HttpStreamClient`
instead of a raw HTTP client or an atomic ffmpeg subprocess, so pause/resume
and progress reporting come from already-tested shared code.
"""

from __future__ import annotations

import threading
from pathlib import Path

from app.domain.downloads.entities.download import Download
from app.domain.downloads.interfaces.progress_reporter import ProgressReporter
from app.domain.downloads.value_objects.headers import HttpHeaders
from app.domain.downloads.value_objects.progress import DownloadProgress
from app.domain.downloads.value_objects.speed import DownloadSpeed
from app.engine.backends.base import BackendResult
from app.infrastructure.networking.http_stream_client import HttpStreamClient


def fetch_progressive_stream(
    url: str,
    path: Path,
    cancel_event: threading.Event,
    pause_event: threading.Event,
    http_client: HttpStreamClient,
    *,
    custom_headers: HttpHeaders | None = None,
    progress_reporter: ProgressReporter | None = None,
    download: Download,
) -> BackendResult:
    """Fetch `url` into `path`, resuming from `path`'s existing size if present.

    Checked cooperatively between chunks, exactly like `SegmentWorker`'s loop:
    a pause leaves the partially-written file in place (the next call resumes
    from its current size via Range), a cancel leaves it in place too (the
    caller decides whether to delete it).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    start_byte = path.stat().st_size if path.exists() else 0

    meta = http_client.inspect(url, custom_headers)
    total_bytes = meta.content_length if (meta.content_length or 0) > 0 else None

    if total_bytes is not None and start_byte >= total_bytes:
        return BackendResult.COMPLETED

    # An unknown content-length means resumability can't be validated: restart
    # from scratch rather than risk appending a full refetch on top of
    # whatever bytes are already on disk.
    if total_bytes is None:
        start_byte = 0

    end_byte = (total_bytes - 1) if total_bytes is not None else None
    mode = "ab" if start_byte > 0 else "wb"

    with open(path, mode) as f:
        if end_byte is not None:
            chunks = http_client.stream_range(
                url,
                start_byte,
                end_byte,
                custom_headers,
                etag=meta.etag,
                last_modified=meta.last_modified,
            )
        else:
            # Size unknown: fetch the whole resource in one shot (no server
            # support for resuming an unknown-length stream mid-flight).
            chunks = http_client.stream_full(url, custom_headers)

        downloaded = start_byte
        for chunk in chunks:
            if cancel_event.is_set():
                return BackendResult.CANCELLED
            if pause_event.is_set():
                return BackendResult.PAUSED
            f.write(chunk)
            downloaded += len(chunk)
            if progress_reporter:
                progress_reporter.report_progress(
                    download.id,
                    DownloadProgress(
                        downloaded_bytes=downloaded,
                        total_bytes=total_bytes,
                        speed=DownloadSpeed(bytes_per_second=0.0),
                        eta_seconds=None,
                    ),
                )

    return BackendResult.COMPLETED
