"""YouTube extraction and download backend using yt-dlp."""

from __future__ import annotations

import threading
from typing import Any

from app.domain.downloads.entities.download import Download
from app.domain.downloads.interfaces.progress_reporter import ProgressReporter
from app.engine.backends.base import DownloadBackend


class YouTubeBackend(DownloadBackend):
    """Encapsulates yt-dlp resolution and download for YouTube page URLs."""

    def execute(
        self,
        download: Download,
        cancel_event: threading.Event,
        progress_reporter: ProgressReporter | None = None,
    ) -> bool:
        try:
            import yt_dlp  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "YouTube download requires 'yt-dlp' to be installed in the Python environment."
            ) from exc

        download.final_path.parent.mkdir(parents=True, exist_ok=True)
        outtmpl = str(download.final_path)

        def _progress_hook(d: dict[str, Any]) -> None:
            if cancel_event.is_set():
                raise RuntimeError("Download cancelled")
            if d.get("status") == "downloading":
                downloaded = int(d.get("downloaded_bytes") or 0)
                total = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
                download.downloaded_bytes = downloaded
                if total > 0:
                    download.total_size = total

        ydl_opts: dict[str, Any] = {
            "outtmpl": outtmpl,
            "format": "bestvideo+bestaudio/best",
            "merge_output_format": "mp4",
            "quiet": True,
            "no_warnings": True,
            "progress_hooks": [_progress_hook],
        }

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([download.url.raw])

        return not cancel_event.is_set()
