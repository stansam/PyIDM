"""Tests for YouTubeBackend's persistent-temp-dir pause/resume.

`yt-dlp` isn't a hard dependency of the test environment, so these tests
install a fake `yt_dlp` module into `sys.modules` rather than exercising the
real library — real Range-resume behavior is yt-dlp's own responsibility;
what these tests prove is that this backend reuses the *same* temp directory
and output template across a pause and a subsequent resume call, which is
the only thing standing between yt-dlp's built-in resume support and it
actually firing.
"""

from __future__ import annotations

import sys
import threading
import types
from pathlib import Path
from typing import Any, ClassVar

import pytest

from app.domain.downloads.entities.download import Download
from app.domain.downloads.value_objects.ids import create_download_id
from app.domain.downloads.value_objects.url import DownloadUrl
from app.engine.backends.base import BackendResult
from app.engine.backends.ffmpeg_runner import FFmpegRunner
from app.engine.backends.youtube import YouTubeBackend
from app.infrastructure.networking.http_stream_client import HttpStreamClient


class _FakeYoutubeDL:
    """Stand-in for `yt_dlp.YoutubeDL` recording the outtmpl dir used and
    letting a test control what happens when `download()` is called.
    """

    seen_temp_dirs: ClassVar[list[Path]] = []
    seen_formats: ClassVar[list[str]] = []

    def __init__(self, opts: dict[str, Any]) -> None:
        self.opts = opts
        _FakeYoutubeDL.seen_temp_dirs.append(Path(opts["outtmpl"]).parent)
        _FakeYoutubeDL.seen_formats.append(opts["format"])

    def __enter__(self) -> _FakeYoutubeDL:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def download(self, _urls: list[str]) -> None:
        temp_dir = Path(self.opts["outtmpl"]).parent
        for hook in self.opts["progress_hooks"]:
            hook(
                {
                    "status": "downloading",
                    "downloaded_bytes": 100,
                    "total_bytes": 1000,
                    "speed": 500.0,
                    "eta": 2,
                }
            )
        (temp_dir / "fakeid.mp4").write_bytes(b"VIDEO_BYTES")


@pytest.fixture(autouse=True)
def _reset_fake_dl() -> None:
    _FakeYoutubeDL.seen_temp_dirs = []
    _FakeYoutubeDL.seen_formats = []


def _install_fake_yt_dlp(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_module = types.ModuleType("yt_dlp")
    fake_module.YoutubeDL = _FakeYoutubeDL  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yt_dlp", fake_module)


def _make_download(tmp_path: Path) -> Download:
    return Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://www.youtube.com/watch?v=abc123"),
        destination_directory=tmp_path,
        filename="video.mp4",
    )


def test_youtube_backend_pause_leaves_temp_dir_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_yt_dlp(monkeypatch)
    download = _make_download(tmp_path)
    backend = YouTubeBackend()
    pause_event = threading.Event()
    pause_event.set()

    result = backend.execute(download, threading.Event(), pause_event, HttpStreamClient())

    assert result is BackendResult.PAUSED
    temp_dir = tmp_path / f".pyidm_youtube_{download.id}"
    assert temp_dir.exists()
    assert not download.final_path.exists()


def test_youtube_backend_resume_reuses_the_same_temp_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_yt_dlp(monkeypatch)
    download = _make_download(tmp_path)
    backend = YouTubeBackend()

    pause_event = threading.Event()
    pause_event.set()
    paused = backend.execute(download, threading.Event(), pause_event, HttpStreamClient())
    assert paused is BackendResult.PAUSED
    assert len(_FakeYoutubeDL.seen_temp_dirs) == 1
    first_temp_dir = _FakeYoutubeDL.seen_temp_dirs[0]

    completed = backend.execute(download, threading.Event(), threading.Event(), HttpStreamClient())

    assert completed is BackendResult.COMPLETED
    assert len(_FakeYoutubeDL.seen_temp_dirs) == 2
    assert _FakeYoutubeDL.seen_temp_dirs[1] == first_temp_dir
    assert download.final_path.read_bytes() == b"VIDEO_BYTES"
    assert not first_temp_dir.exists()


def test_youtube_backend_completes_and_cleans_up_temp_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_yt_dlp(monkeypatch)
    download = _make_download(tmp_path)
    backend = YouTubeBackend()

    result = backend.execute(download, threading.Event(), threading.Event(), HttpStreamClient())

    assert result is BackendResult.COMPLETED
    assert download.final_path.read_bytes() == b"VIDEO_BYTES"
    assert not (tmp_path / f".pyidm_youtube_{download.id}").exists()


def test_youtube_backend_cancel_mid_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_yt_dlp(monkeypatch)
    download = _make_download(tmp_path)
    backend = YouTubeBackend()
    cancel_event = threading.Event()
    cancel_event.set()

    result = backend.execute(download, cancel_event, threading.Event(), HttpStreamClient())

    assert result is BackendResult.CANCELLED


def test_youtube_backend_requires_yt_dlp_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "yt_dlp", None)
    download = _make_download(tmp_path)
    backend = YouTubeBackend()

    with pytest.raises(RuntimeError, match="yt-dlp"):
        backend.execute(download, threading.Event(), threading.Event(), HttpStreamClient())


def test_youtube_backend_uses_selected_video_format_id_from_variant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EXT-03: a quality picked in DownloadConfirmationDialog's YouTube
    picker arrives as download.variant["format_id"]; a video-only format
    must still be merged with the best audio track."""
    _install_fake_yt_dlp(monkeypatch)
    download = _make_download(tmp_path)
    download.variant = {
        "kind": "youtube-format",
        "format_id": "137",
        "is_audio_only": False,
        "video_id": "abc123",
    }
    backend = YouTubeBackend()

    backend.execute(download, threading.Event(), threading.Event(), HttpStreamClient())

    assert _FakeYoutubeDL.seen_formats == ["137+bestaudio/best"]


def test_youtube_backend_uses_selected_audio_only_format_id_without_merging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_yt_dlp(monkeypatch)
    download = _make_download(tmp_path)
    download.variant = {
        "kind": "youtube-format",
        "format_id": "140",
        "is_audio_only": True,
        "video_id": "abc123",
    }
    backend = YouTubeBackend()

    backend.execute(download, threading.Event(), threading.Event(), HttpStreamClient())

    assert _FakeYoutubeDL.seen_formats == ["140"]


def test_youtube_backend_falls_back_to_best_when_no_format_id_chosen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No variant at all (today's unchanged default) still works exactly
    as before this change."""
    _install_fake_yt_dlp(monkeypatch)
    download = _make_download(tmp_path)
    backend = YouTubeBackend()

    backend.execute(download, threading.Event(), threading.Event(), HttpStreamClient())

    assert _FakeYoutubeDL.seen_formats == ["bestvideo+bestaudio/best"]


def test_youtube_backend_requires_ffmpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_yt_dlp(monkeypatch)
    monkeypatch.setattr(FFmpegRunner, "find_binary", staticmethod(lambda: None))
    download = _make_download(tmp_path)
    backend = YouTubeBackend()

    with pytest.raises(RuntimeError, match="ffmpeg"):
        backend.execute(download, threading.Event(), threading.Event(), HttpStreamClient())
