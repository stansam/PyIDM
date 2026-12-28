"""YouTube extraction and download backend using yt-dlp.

Real pause/resume reuses yt-dlp's own built-in Range-resume (`continuedl`,
on by default): that only kicks in when the *same* output directory and
filename template are reused across calls, so unlike a one-shot download
this backend keeps a stable `<final_path's dir>/.pyidm_youtube_<id>/`
directory across pause/resume instead of a `tempfile.TemporaryDirectory`
that gets wiped every call. The directory is only removed once the final
file has been successfully moved to `download.final_path`.
"""

from __future__ import annotations

import shutil
import threading
from typing import Any

from app.domain.downloads.entities.download import Download
from app.domain.downloads.interfaces.progress_reporter import ProgressReporter
from app.domain.downloads.value_objects.progress import DownloadProgress
from app.domain.downloads.value_objects.speed import DownloadSpeed
from app.engine.backends.base import BackendResult, DownloadBackend
from app.engine.backends.ffmpeg_runner import FFmpegRunner
from app.infrastructure.networking.http_stream_client import HttpStreamClient


class _PausedError(Exception):
    """Raised from the progress hook to stop yt-dlp without touching the temp dir."""


class YouTubeBackend(DownloadBackend):
    """Encapsulates yt-dlp resolution and download for YouTube page URLs."""

    def execute(
        self,
        download: Download,
        cancel_event: threading.Event,
        pause_event: threading.Event,
        http_client: HttpStreamClient,
        progress_reporter: ProgressReporter | None = None,
        live_cap_seconds: float | None = None,
    ) -> BackendResult:
        try:
            import yt_dlp  # type: ignore[import-untyped]
        except ImportError as exc:
            raise RuntimeError(
                "YouTube download requires 'yt-dlp' to be installed in the Python environment."
            ) from exc

        if not FFmpegRunner.find_binary():
            raise RuntimeError(
                "YouTube download requires ffmpeg on PATH to merge video and audio streams."
            )

        download.final_path.parent.mkdir(parents=True, exist_ok=True)
        temp_dir = download.final_path.parent / f".pyidm_youtube_{download.id}"
        temp_dir.mkdir(parents=True, exist_ok=True)

        def _progress_hook(d: dict[str, Any]) -> None:
            if cancel_event.is_set():
                raise RuntimeError("Download cancelled")
            if pause_event.is_set():
                raise _PausedError("Download paused")
            if d.get("status") == "downloading":
                downloaded = int(d.get("downloaded_bytes") or 0)
                total = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
                speed = float(d.get("speed") or 0.0)
                download.downloaded_bytes = downloaded
                if total > 0:
                    download.total_size = total
                if progress_reporter is not None:
                    progress_reporter.report_progress(
                        download.id,
                        DownloadProgress(
                            downloaded_bytes=downloaded,
                            total_bytes=total or download.total_size,
                            speed=DownloadSpeed(bytes_per_second=speed),
                            eta_seconds=int(d["eta"]) if isinstance(d.get("eta"), (int, float)) else None,
                        ),
                    )

        # EXT-03: a confirmation-dialog-resolved quality choice (see
        # DownloadConfirmationDialog's YouTubeFormatProbeThread) lands here as
        # download.variant["format_id"]; falls back to yt-dlp's own "best"
        # heuristic when no specific format was chosen (e.g. dialog disabled,
        # or GUI not running at enqueue time).
        variant = download.variant if isinstance(download.variant, dict) else {}
        format_id = variant.get("format_id")
        if isinstance(format_id, str) and format_id:
            format_selector = format_id if variant.get("is_audio_only") else f"{format_id}+bestaudio/best"
        else:
            format_selector = "bestvideo+bestaudio/best"

        outtmpl = str(temp_dir / "%(id)s.%(ext)s")
        ydl_opts: dict[str, Any] = {
            "outtmpl": outtmpl,
            "format": format_selector,
            "merge_output_format": "mp4",
            "quiet": True,
            "no_warnings": True,
            "continuedl": True,
            "progress_hooks": [_progress_hook],
        }

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([download.url.raw])
        except _PausedError:
            return BackendResult.PAUSED
        except RuntimeError as exc:
            if cancel_event.is_set() or "cancelled" in str(exc).lower():
                return BackendResult.CANCELLED
            raise

        if cancel_event.is_set():
            return BackendResult.CANCELLED

        produced = [p for p in temp_dir.iterdir() if p.is_file()]
        if not produced:
            raise RuntimeError("yt-dlp finished without producing an output file.")

        produced[0].replace(download.final_path)
        shutil.rmtree(temp_dir, ignore_errors=True)

        return BackendResult.COMPLETED
