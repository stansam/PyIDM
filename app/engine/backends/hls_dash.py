"""HLS, DASH, and Mux streaming backends using FFmpegRunner."""

from __future__ import annotations

import threading

from app.domain.downloads.entities.download import Download
from app.domain.downloads.interfaces.progress_reporter import ProgressReporter
from app.engine.backends.base import DownloadBackend
from app.engine.backends.ffmpeg_runner import FFmpegRunner


class HLSBackend(DownloadBackend):
    """Backend for HLS (.m3u8) streams."""

    def execute(
        self,
        download: Download,
        cancel_event: threading.Event,
        progress_reporter: ProgressReporter | None = None,
    ) -> bool:
        return FFmpegRunner.run(
            download.url.raw,
            download.final_path,
            cancel_event,
            kind="HLS",
            companion_audio_url=download.companion_audio_url,
            custom_headers=download.custom_headers,
        )


class DASHBackend(DownloadBackend):
    """Backend for DASH (.mpd) streams."""

    def execute(
        self,
        download: Download,
        cancel_event: threading.Event,
        progress_reporter: ProgressReporter | None = None,
    ) -> bool:
        return FFmpegRunner.run(
            download.url.raw,
            download.final_path,
            cancel_event,
            kind="DASH",
            companion_audio_url=download.companion_audio_url,
            custom_headers=download.custom_headers,
        )


class MuxBackend(DownloadBackend):
    """Backend for muxing progressive video + companion audio streams."""

    def execute(
        self,
        download: Download,
        cancel_event: threading.Event,
        progress_reporter: ProgressReporter | None = None,
    ) -> bool:
        return FFmpegRunner.run(
            download.url.raw,
            download.final_path,
            cancel_event,
            kind="MUX",
            companion_audio_url=download.companion_audio_url,
            custom_headers=download.custom_headers,
        )
