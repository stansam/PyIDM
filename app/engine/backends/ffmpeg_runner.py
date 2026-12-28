"""Dedicated FFmpeg subprocess runner with safe stderr draining and cancellation."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from app.domain.downloads.value_objects.headers import HttpHeaders


class FFmpegRunner:
    """Runs FFmpeg safely without stderr pipe deadlocks or zombie processes."""

    @staticmethod
    def find_binary() -> str | None:
        return shutil.which("ffmpeg")

    @classmethod
    def run(
        cls,
        input_url: str,
        output_path: Path,
        cancel_event: threading.Event,
        *,
        kind: str = "MEDIA",
        companion_audio_url: str | None = None,
        custom_headers: HttpHeaders | None = None,
    ) -> bool:
        ffmpeg_bin = cls.find_binary()
        if not ffmpeg_bin:
            raise RuntimeError(
                f"{kind} download requires ffmpeg on PATH, but ffmpeg was not found."
            )

        output_path.parent.mkdir(parents=True, exist_ok=True)
        cmd: list[str] = [ffmpeg_bin, "-nostdin", "-loglevel", "error", "-y"]

        if custom_headers:
            hdr_str = "".join(f"{k}: {v}\r\n" for k, v in custom_headers.to_dict().items())
            if hdr_str:
                cmd.extend(["-headers", hdr_str])

        if kind == "HLS":
            cmd.extend(["-protocol_whitelist", "file,http,https,tcp,tls,crypto"])

        cmd.extend(["-i", input_url])
        if companion_audio_url:
            cmd.extend(["-i", companion_audio_url, "-map", "0:v:0", "-map", "1:a:0"])
        else:
            cmd.extend(["-map", "0"])

        cmd.extend(["-c", "copy", "-movflags", "+faststart", str(output_path)])
        return cls._run_subprocess(cmd, kind, cancel_event)

    @classmethod
    def mux(
        cls,
        video_path: Path,
        audio_path: Path,
        output_path: Path,
        cancel_event: threading.Event | None = None,
    ) -> bool:
        """Mux two already-fully-downloaded local files into one final output.

        Fast and idempotent (safe to simply re-run), so unlike `run()` it
        doesn't need pause support — only an optional cancel.
        """
        ffmpeg_bin = cls.find_binary()
        if not ffmpeg_bin:
            raise RuntimeError("Muxing requires ffmpeg on PATH, but ffmpeg was not found.")

        output_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            ffmpeg_bin,
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(video_path),
            "-i",
            str(audio_path),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(output_path),
        ]
        return cls._run_subprocess(cmd, "MUX", cancel_event or threading.Event())

    @classmethod
    def concat(
        cls,
        filelist_path: Path,
        output_path: Path,
        cancel_event: threading.Event | None = None,
    ) -> bool:
        """Concatenate a `-f concat` demuxer filelist of already-downloaded local
        HLS/DASH segment files (e.g. MPEG-TS segments) into one final output.
        """
        ffmpeg_bin = cls.find_binary()
        if not ffmpeg_bin:
            raise RuntimeError(
                "Assembling an HLS/DASH stream requires ffmpeg on PATH, but ffmpeg was not found."
            )

        output_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            ffmpeg_bin,
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(filelist_path),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(output_path),
        ]
        return cls._run_subprocess(cmd, "CONCAT", cancel_event or threading.Event())

    @staticmethod
    def _run_subprocess(cmd: list[str], kind: str, cancel_event: threading.Event) -> bool:
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as stderr_file:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=stderr_file,
                text=True,
            )
            while proc.poll() is None:
                if cancel_event.is_set():
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                    return False
                cancel_event.wait(0.25)

            if proc.returncode != 0:
                stderr_file.seek(0)
                err = stderr_file.read()
                raise RuntimeError(f"ffmpeg {kind} failed (code {proc.returncode}): {err[-300:]}")

        return True
