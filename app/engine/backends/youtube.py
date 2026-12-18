"""YouTube extraction and download backend using yt-dlp."""

from __future__ import annotations

import tempfile
import threading
from pathlib import Path
from typing import Any

from app.domain.downloads.entities.download import Download
from app.domain.downloads.interfaces.progress_reporter import ProgressReporter
from app.domain.downloads.value_objects.progress import DownloadProgress
from app.domain.downloads.value_objects.speed import DownloadSpeed
from app.engine.backends.base import DownloadBackend
from app.engine.backends.ffmpeg_runner import FFmpegRunner


class YouTubeBackend(DownloadBackend):
    """Encapsulates yt-dlp resolution and download for YouTube page URLs."""

    def execute(
        self,
        download: Download,
        cancel_event: threading.Event,
        progress_reporter: ProgressReporter | None = None,
    ) -> bool:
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

        def _progress_hook(d: dict[str, Any]) -> None:
            if cancel_event.is_set():
                raise RuntimeError("Download cancelled")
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

        with tempfile.TemporaryDirectory(
            dir=download.final_path.parent, ignore_cleanup_errors=True
        ) as tmp_dir:
            outtmpl = str(Path(tmp_dir) / "%(id)s.%(ext)s")
            ydl_opts: dict[str, Any] = {
                "outtmpl": outtmpl,
                "format": "bestvideo+bestaudio/best",
                "merge_output_format": "mp4",
                "quiet": True,
                "no_warnings": True,
                "progress_hooks": [_progress_hook],
            }

            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    ydl.download([download.url.raw])
            except RuntimeError as exc:
                if cancel_event.is_set() or "cancelled" in str(exc).lower():
                    return False
                raise

            if cancel_event.is_set():
                return False

            produced = [p for p in Path(tmp_dir).iterdir() if p.is_file()]
            if not produced:
                raise RuntimeError("yt-dlp finished without producing an output file.")

            produced[0].replace(download.final_path)

        return True
