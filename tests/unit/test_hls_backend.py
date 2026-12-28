"""Tests for the real segment-level HLS downloader (hls_fetch.py)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from typing_extensions import override

from app.domain.downloads.entities.download import Download
from app.domain.downloads.value_objects.ids import create_download_id
from app.domain.downloads.value_objects.url import DownloadUrl
from app.engine.backends.base import BackendResult
from app.engine.backends.ffmpeg_runner import FFmpegRunner
from app.engine.backends.hls_fetch import fetch_hls_stream
from app.engine.media.media_segment_manifest import MediaSegmentManifestStorage
from app.infrastructure.networking.http_stream_client import HttpStreamClient
from tests.fixtures.mock_media_server import MockMediaServer


class CountingEvent(threading.Event):
    """A real threading.Event that auto-sets itself after N `is_set()` checks."""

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


_VOD_PLAYLIST = b"""#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:2
#EXTINF:2.0,
/seg0.ts
#EXTINF:2.0,
/seg1.ts
#EXTINF:2.0,
/seg2.ts
#EXT-X-ENDLIST
"""


def _make_download(tmp_path: Path, playlist_url: str) -> Download:
    return Download(
        id=create_download_id(),
        url=DownloadUrl.parse(playlist_url),
        destination_directory=tmp_path,
        filename="hls_out.mp4",
    )


def _fake_concat(calls: list[tuple[Path, Path]]) -> Callable[..., bool]:
    def fake(
        filelist_path: Path, output_path: Path, _cancel_event: threading.Event | None = None
    ) -> bool:
        calls.append((filelist_path, output_path))
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"concatenated-output")
        return True

    return fake


def test_fetch_hls_stream_vod_completes_and_concats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = MockMediaServer(
        {
            "/playlist.m3u8": _VOD_PLAYLIST,
            "/seg0.ts": b"TS0" * 10,
            "/seg1.ts": b"TS1" * 10,
            "/seg2.ts": b"TS2" * 10,
        }
    )
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(tmp_path, server.url + "/playlist.m3u8")
        manifest_storage = MediaSegmentManifestStorage(tmp_path / ".pyidm_hls_temp")

        calls: list[tuple[Path, Path]] = []
        monkeypatch.setattr(FFmpegRunner, "concat", staticmethod(_fake_concat(calls)))

        result = fetch_hls_stream(
            download, threading.Event(), threading.Event(), http_client, manifest_storage
        )

        assert result is BackendResult.COMPLETED
        assert len(calls) == 1
        assert download.final_path.read_bytes() == b"concatenated-output"
        assert not manifest_storage.get_download_dir(download.id).exists()

        http_client.close()
    finally:
        server.stop()


def test_fetch_hls_stream_fmp4_init_segment_uses_binary_concat_without_ffmpeg(
    tmp_path: Path,
) -> None:
    fmp4_playlist = b"""#EXTM3U
#EXT-X-VERSION:7
#EXT-X-MAP:URI="/init.mp4"
#EXTINF:2.0,
/seg0.m4s
#EXTINF:2.0,
/seg1.m4s
#EXT-X-ENDLIST
"""
    init_bytes = b"INIT_MOOV_BOX"
    seg0_bytes = b"MOOF_MDAT_0"
    seg1_bytes = b"MOOF_MDAT_1"
    server = MockMediaServer(
        {
            "/playlist.m3u8": fmp4_playlist,
            "/init.mp4": init_bytes,
            "/seg0.m4s": seg0_bytes,
            "/seg1.m4s": seg1_bytes,
        }
    )
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(tmp_path, server.url + "/playlist.m3u8")
        manifest_storage = MediaSegmentManifestStorage(tmp_path / ".pyidm_hls_temp")

        result = fetch_hls_stream(
            download, threading.Event(), threading.Event(), http_client, manifest_storage
        )

        assert result is BackendResult.COMPLETED
        assert download.final_path.read_bytes() == init_bytes + seg0_bytes + seg1_bytes

        http_client.close()
    finally:
        server.stop()


def test_fetch_hls_stream_pause_mid_segments_leaves_partial_manifest(tmp_path: Path) -> None:
    server = MockMediaServer(
        {
            "/playlist.m3u8": _VOD_PLAYLIST,
            "/seg0.ts": b"TS0" * 10,
            "/seg1.ts": b"TS1" * 10,
            "/seg2.ts": b"TS2" * 10,
        }
    )
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(tmp_path, server.url + "/playlist.m3u8")
        manifest_storage = MediaSegmentManifestStorage(tmp_path / ".pyidm_hls_temp")

        result = fetch_hls_stream(
            download,
            threading.Event(),
            CountingEvent(trigger_after=1),
            http_client,
            manifest_storage,
        )

        assert result is BackendResult.PAUSED
        manifest = manifest_storage.load(download.id)
        assert manifest is not None
        assert manifest.completed_indices == {0}

        http_client.close()
    finally:
        server.stop()


def test_fetch_hls_stream_resumes_from_partial_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = MockMediaServer(
        {
            "/playlist.m3u8": _VOD_PLAYLIST,
            "/seg0.ts": b"TS0" * 10,
            "/seg1.ts": b"TS1" * 10,
            "/seg2.ts": b"TS2" * 10,
        }
    )
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(tmp_path, server.url + "/playlist.m3u8")
        manifest_storage = MediaSegmentManifestStorage(tmp_path / ".pyidm_hls_temp")

        paused = fetch_hls_stream(
            download,
            threading.Event(),
            CountingEvent(trigger_after=1),
            http_client,
            manifest_storage,
        )
        assert paused is BackendResult.PAUSED

        calls: list[tuple[Path, Path]] = []
        monkeypatch.setattr(FFmpegRunner, "concat", staticmethod(_fake_concat(calls)))

        completed = fetch_hls_stream(
            download, threading.Event(), threading.Event(), http_client, manifest_storage
        )

        assert completed is BackendResult.COMPLETED
        assert len(calls) == 1
        assert not manifest_storage.get_download_dir(download.id).exists()

        http_client.close()
    finally:
        server.stop()


def test_fetch_hls_stream_live_cap_stops_after_cap_without_waiting_for_endlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live_playlist = b"""#EXTM3U
#EXT-X-TARGETDURATION:5
#EXTINF:5.0,
/seg0.ts
#EXTINF:5.0,
/seg1.ts
"""
    server = MockMediaServer(
        {
            "/playlist.m3u8": live_playlist,
            "/seg0.ts": b"TS0" * 10,
            "/seg1.ts": b"TS1" * 10,
        }
    )
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(tmp_path, server.url + "/playlist.m3u8")
        manifest_storage = MediaSegmentManifestStorage(tmp_path / ".pyidm_hls_temp")

        calls: list[tuple[Path, Path]] = []
        monkeypatch.setattr(FFmpegRunner, "concat", staticmethod(_fake_concat(calls)))

        result = fetch_hls_stream(
            download,
            threading.Event(),
            threading.Event(),
            http_client,
            manifest_storage,
            live_cap_seconds=5.0,
        )

        assert result is BackendResult.COMPLETED
        assert len(calls) == 1
        # Only the first segment should have been fetched before the cap tripped.
        assert "/seg1.ts" not in server.request_paths

        http_client.close()
    finally:
        server.stop()


def test_fetch_hls_stream_live_stalls_after_max_empty_polls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stalled_live_playlist = b"""#EXTM3U
#EXTINF:2.0,
/seg0.ts
"""
    server = MockMediaServer({"/playlist.m3u8": stalled_live_playlist, "/seg0.ts": b"TS0" * 10})
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(tmp_path, server.url + "/playlist.m3u8")
        manifest_storage = MediaSegmentManifestStorage(tmp_path / ".pyidm_hls_temp")

        def _no_sleep(_seconds: float) -> None:
            return None

        calls: list[tuple[Path, Path]] = []
        monkeypatch.setattr(FFmpegRunner, "concat", staticmethod(_fake_concat(calls)))
        monkeypatch.setattr(time, "sleep", _no_sleep)

        result = fetch_hls_stream(
            download, threading.Event(), threading.Event(), http_client, manifest_storage
        )

        assert result is BackendResult.COMPLETED
        assert len(calls) == 1
        manifest = manifest_storage.load(download.id)
        # Manifest storage is cleaned up on success; re-check via the completed call count instead.
        assert manifest is None

        http_client.close()
    finally:
        server.stop()


def test_fetch_hls_stream_rejects_aes128_encryption(tmp_path: Path) -> None:
    encrypted_playlist = b"""#EXTM3U
#EXT-X-KEY:METHOD=AES-128,URI="/key"
#EXTINF:2.0,
/seg0.ts
#EXT-X-ENDLIST
"""
    server = MockMediaServer({"/playlist.m3u8": encrypted_playlist, "/seg0.ts": b"TS0" * 10})
    server.start()
    try:
        http_client = HttpStreamClient()
        download = _make_download(tmp_path, server.url + "/playlist.m3u8")
        manifest_storage = MediaSegmentManifestStorage(tmp_path / ".pyidm_hls_temp")

        with pytest.raises(RuntimeError, match="AES-128"):
            fetch_hls_stream(
                download, threading.Event(), threading.Event(), http_client, manifest_storage
            )

        http_client.close()
    finally:
        server.stop()
