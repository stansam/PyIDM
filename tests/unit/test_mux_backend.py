"""Tests for MuxBackend's real pause/resume/cancel via fetch_progressive_stream."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from typing_extensions import override

from app.domain.downloads.entities.download import Download
from app.domain.downloads.value_objects.ids import create_download_id
from app.domain.downloads.value_objects.url import DownloadUrl
from app.engine.backends.base import BackendResult
from app.engine.backends.ffmpeg_runner import FFmpegRunner
from app.engine.backends.hls_dash import MuxBackend
from app.engine.backends.mux_fetch import fetch_progressive_stream
from app.infrastructure.networking.http_stream_client import HttpStreamClient
from tests.fixtures.mock_http_server import MockHttpHandler, MockHttpServer


class CountingEvent(threading.Event):
    """A real threading.Event that auto-sets itself after N `is_set()` checks.

    Lets a test deterministically pause/cancel mid-stream without racing a
    background timer thread against chunk delivery.
    """

    def __init__(self, trigger_after: int) -> None:
        super().__init__()
        self._checks = 0
        self._trigger_after = trigger_after

    @override
    def is_set(self) -> bool:
        self._checks += 1
        if self._checks > self._trigger_after:
            super().set()
        return super().is_set()


def _make_download(
    tmp_path: Path, *, companion_audio_url: str | None, url: str = "http://127.0.0.1:1/video"
) -> Download:
    return Download(
        id=create_download_id(),
        url=DownloadUrl.parse(url),
        destination_directory=tmp_path,
        filename="final.mp4",
        companion_audio_url=companion_audio_url,
    )


def test_mux_backend_requires_companion_audio_url(tmp_path: Path) -> None:
    download = _make_download(tmp_path, companion_audio_url=None)
    backend = MuxBackend()

    with pytest.raises(RuntimeError, match="companion_audio_url"):
        backend.execute(
            download, threading.Event(), threading.Event(), HttpStreamClient()
        )


def test_fetch_progressive_stream_pause_mid_flight_leaves_partial_file(
    tmp_path: Path,
) -> None:
    server = MockHttpServer()
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(tmp_path, companion_audio_url=server.url + "/audio")
        dest = tmp_path / "video.tmp"

        result = fetch_progressive_stream(
            server.url,
            dest,
            threading.Event(),
            CountingEvent(trigger_after=2),
            http_client,
            download=download,
        )

        assert result is BackendResult.PAUSED
        assert dest.exists()
        assert 0 < dest.stat().st_size < len(MockHttpHandler.payload)

        http_client.close()
    finally:
        server.stop()


def test_fetch_progressive_stream_resumes_from_partial_bytes(tmp_path: Path) -> None:
    server = MockHttpServer()
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(tmp_path, companion_audio_url=server.url + "/audio")
        dest = tmp_path / "video.tmp"

        paused = fetch_progressive_stream(
            server.url,
            dest,
            threading.Event(),
            CountingEvent(trigger_after=2),
            http_client,
            download=download,
        )
        assert paused is BackendResult.PAUSED
        partial_size = dest.stat().st_size
        assert 0 < partial_size < len(MockHttpHandler.payload)

        completed = fetch_progressive_stream(
            server.url,
            dest,
            threading.Event(),
            threading.Event(),
            http_client,
            download=download,
        )

        assert completed is BackendResult.COMPLETED
        assert dest.read_bytes() == MockHttpHandler.payload

        http_client.close()
    finally:
        server.stop()


def test_fetch_progressive_stream_cancel_mid_flight(tmp_path: Path) -> None:
    server = MockHttpServer()
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(tmp_path, companion_audio_url=server.url + "/audio")
        dest = tmp_path / "video.tmp"

        result = fetch_progressive_stream(
            server.url,
            dest,
            CountingEvent(trigger_after=2),
            threading.Event(),
            http_client,
            download=download,
        )

        assert result is BackendResult.CANCELLED

        http_client.close()
    finally:
        server.stop()


def test_fetch_progressive_stream_already_complete_short_circuits(tmp_path: Path) -> None:
    server = MockHttpServer()
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(tmp_path, companion_audio_url=server.url + "/audio")
        dest = tmp_path / "video.tmp"
        dest.write_bytes(MockHttpHandler.payload)

        result = fetch_progressive_stream(
            server.url,
            dest,
            threading.Event(),
            threading.Event(),
            http_client,
            download=download,
        )

        assert result is BackendResult.COMPLETED
        assert dest.read_bytes() == MockHttpHandler.payload

        http_client.close()
    finally:
        server.stop()


def test_mux_backend_pauses_on_video_fetch_without_touching_audio(
    tmp_path: Path,
) -> None:
    server = MockHttpServer()
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(
            tmp_path, companion_audio_url=server.url + "/audio", url=server.url + "/video"
        )
        backend = MuxBackend()

        result = backend.execute(
            download,
            threading.Event(),
            CountingEvent(trigger_after=2),
            http_client,
        )

        assert result is BackendResult.PAUSED
        temp_dir = download.final_path.parent / f".pyidm_mux_{download.id}"
        assert (temp_dir / "video.tmp").exists()
        assert not (temp_dir / "audio.tmp").exists()
        assert not download.final_path.exists()

        http_client.close()
    finally:
        server.stop()


def test_mux_backend_completes_and_invokes_mux_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = MockHttpServer()
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(
            tmp_path, companion_audio_url=server.url + "/audio", url=server.url + "/video"
        )
        backend = MuxBackend()

        calls: list[tuple[Path, Path, Path]] = []

        def fake_mux(
            video_path: Path,
            audio_path: Path,
            output_path: Path,
            _cancel_event: threading.Event | None = None,
        ) -> bool:
            calls.append((video_path, audio_path, output_path))
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(b"muxed")
            return True

        monkeypatch.setattr(FFmpegRunner, "mux", staticmethod(fake_mux))

        result = backend.execute(
            download,
            threading.Event(),
            threading.Event(),
            http_client,
        )

        assert result is BackendResult.COMPLETED
        assert len(calls) == 1
        video_path, audio_path, output_path = calls[0]
        assert video_path.name == "video.tmp"
        assert audio_path.name == "audio.tmp"
        assert output_path == download.final_path
        assert download.final_path.read_bytes() == b"muxed"

        temp_dir = download.final_path.parent / f".pyidm_mux_{download.id}"
        assert not temp_dir.exists()

        http_client.close()
    finally:
        server.stop()
