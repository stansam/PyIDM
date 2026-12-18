"""HLS and DASH streaming backends using ffmpeg."""

from __future__ import annotations

import shutil
import subprocess
import threading

from app.domain.downloads.entities.download import Download
from app.domain.downloads.interfaces.progress_reporter import ProgressReporter
from app.engine.backends.base import DownloadBackend


def _run_ffmpeg(
    download: Download,
    cancel_event: threading.Event,
    kind: str,
) -> bool:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError(
            f"{kind} download requires ffmpeg on PATH, but ffmpeg was not found."
        )

    download.final_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg_bin, "-y", "-i", download.url.raw]
    if download.companion_audio_url:
        cmd.extend(["-i", download.companion_audio_url])
    cmd.extend(["-c", "copy", str(download.final_path)])

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    while proc.poll() is None:
        if cancel_event.is_set():
            proc.terminate()
            proc.wait(timeout=5)
            return False
        cancel_event.wait(0.25)

    if proc.returncode != 0:
        err = proc.stderr.read() if proc.stderr else ""
        raise RuntimeError(f"ffmpeg {kind} failed (code {proc.returncode}): {err[-300:]}")
    return True


class HLSBackend(DownloadBackend):
    """Backend for HLS (.m3u8) streams."""

    def execute(
        self,
        download: Download,
        cancel_event: threading.Event,
        progress_reporter: ProgressReporter | None = None,
    ) -> bool:
        return _run_ffmpeg(download, cancel_event, "HLS")


class DASHBackend(DownloadBackend):
    """Backend for DASH (.mpd) streams."""

    def execute(
        self,
        download: Download,
        cancel_event: threading.Event,
        progress_reporter: ProgressReporter | None = None,
    ) -> bool:
        return _run_ffmpeg(download, cancel_event, "DASH")
