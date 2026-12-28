"""HLS, DASH, and Mux streaming backends.

`HLSBackend` and `DASHBackend` both fetch real individual segments (see
`hls_fetch.py`/`dash_fetch.py`) instead of running one atomic
`ffmpeg -c copy` subprocess, giving them real pause/resume/progress.
`MuxBackend`'s two inputs are plain progressive HTTP URLs, so it gets real
pause/resume for free by routing each through the standard engine's
`HttpStreamClient` instead of handing them to ffmpeg directly.
"""

from __future__ import annotations

import shutil
import threading

from app.domain.downloads.entities.download import Download
from app.domain.downloads.interfaces.progress_reporter import ProgressReporter
from app.engine.backends.base import BackendResult, DownloadBackend
from app.engine.backends.dash_fetch import fetch_dash_stream
from app.engine.backends.ffmpeg_runner import FFmpegRunner
from app.engine.backends.hls_fetch import fetch_hls_stream
from app.engine.backends.mux_fetch import fetch_progressive_stream
from app.engine.media.media_segment_manifest import MediaSegmentManifestStorage
from app.infrastructure.networking.http_stream_client import HttpStreamClient


class HLSBackend(DownloadBackend):
    """Backend for HLS (.m3u8) streams, fetched segment-by-segment."""

    def execute(
        self,
        download: Download,
        cancel_event: threading.Event,
        pause_event: threading.Event,
        http_client: HttpStreamClient,
        progress_reporter: ProgressReporter | None = None,
        live_cap_seconds: float | None = None,
    ) -> BackendResult:
        manifest_storage = MediaSegmentManifestStorage(
            download.final_path.parent / ".pyidm_hls_temp"
        )
        return fetch_hls_stream(
            download,
            cancel_event,
            pause_event,
            http_client,
            manifest_storage,
            progress_reporter,
            live_cap_seconds,
        )


class DASHBackend(DownloadBackend):
    """Backend for DASH (.mpd) streams, fetched Representation-by-Representation."""

    def execute(
        self,
        download: Download,
        cancel_event: threading.Event,
        pause_event: threading.Event,
        http_client: HttpStreamClient,
        progress_reporter: ProgressReporter | None = None,
        live_cap_seconds: float | None = None,
    ) -> BackendResult:
        manifest_storage = MediaSegmentManifestStorage(
            download.final_path.parent / ".pyidm_dash_temp"
        )
        return fetch_dash_stream(
            download,
            cancel_event,
            pause_event,
            http_client,
            manifest_storage,
            progress_reporter,
            live_cap_seconds,
        )


class MuxBackend(DownloadBackend):
    """Backend for muxing a progressive video stream with a companion audio stream.

    Both inputs are plain HTTP URLs, so each is fetched through the standard
    engine's `HttpStreamClient` (via `fetch_progressive_stream`) into its own
    temp file, giving real pause/resume/cancel and progress reporting for
    free, before a single final `ffmpeg` mux combines the two completed
    local files.
    """

    def execute(
        self,
        download: Download,
        cancel_event: threading.Event,
        pause_event: threading.Event,
        http_client: HttpStreamClient,
        progress_reporter: ProgressReporter | None = None,
        live_cap_seconds: float | None = None,
    ) -> BackendResult:
        if not download.companion_audio_url:
            raise RuntimeError("MuxBackend requires download.companion_audio_url to be set")

        temp_dir = download.final_path.parent / f".pyidm_mux_{download.id}"
        video_path = temp_dir / "video.tmp"
        audio_path = temp_dir / "audio.tmp"

        video_result = fetch_progressive_stream(
            download.url.raw,
            video_path,
            cancel_event,
            pause_event,
            http_client,
            custom_headers=download.custom_headers,
            progress_reporter=progress_reporter,
            download=download,
        )
        if video_result is not BackendResult.COMPLETED:
            return video_result

        audio_result = fetch_progressive_stream(
            download.companion_audio_url,
            audio_path,
            cancel_event,
            pause_event,
            http_client,
            custom_headers=download.custom_headers,
            progress_reporter=progress_reporter,
            download=download,
        )
        if audio_result is not BackendResult.COMPLETED:
            return audio_result

        ok = FFmpegRunner.mux(video_path, audio_path, download.final_path, cancel_event)
        shutil.rmtree(temp_dir, ignore_errors=True)
        return BackendResult.COMPLETED if ok else BackendResult.CANCELLED
