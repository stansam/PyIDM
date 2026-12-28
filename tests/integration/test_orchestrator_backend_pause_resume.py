"""Integration tests for ENGINE-07: the orchestrator must distinguish a backend's
PAUSED result from CANCELLED, and a paused backend-driven download must be
resumable to completion, not just cancellable.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from app.domain.downloads.entities.download import Download
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.value_objects.ids import create_download_id
from app.domain.downloads.value_objects.url import DownloadUrl
from app.engine.backends.ffmpeg_runner import FFmpegRunner
from app.engine.downloader.orchestrator import DownloadOrchestrator
from app.infrastructure.filesystem.manifest_storage import JsonManifestStorage
from app.infrastructure.networking.http_stream_client import HttpStreamClient
from app.infrastructure.persistence.database import (
    create_session_factory,
    create_sqlite_engine,
    init_database,
)
from app.infrastructure.persistence.repositories import (
    SqlDownloadRepository,
    SqlSegmentRepository,
)
from tests.fixtures.mock_http_server import MockHttpServer
from tests.fixtures.mock_media_server import MockMediaServer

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

_DASH_MPD = b"""<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT6S">
  <Period>
    <AdaptationSet mimeType="video/mp4" contentType="video">
      <Representation id="v1" bandwidth="1000000">
        <SegmentList duration="2" timescale="1">
          <Initialization sourceURL="/init.mp4"/>
          <SegmentURL media="/seg1.m4s"/>
          <SegmentURL media="/seg2.m4s"/>
          <SegmentURL media="/seg3.m4s"/>
        </SegmentList>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""


def _make_orchestrator(
    tmp_path: Path, download: Download, http_client: HttpStreamClient
) -> DownloadOrchestrator:
    db_path = tmp_path / "test.db"
    engine = create_sqlite_engine(db_path)
    init_database(engine)
    session_factory = create_session_factory(engine)
    dl_repo = SqlDownloadRepository(session_factory)
    seg_repo = SqlSegmentRepository(session_factory, tmp_path / ".pyidm_temp")
    manifest_storage = JsonManifestStorage(tmp_path / ".pyidm_temp")
    dl_repo.save(download)
    return DownloadOrchestrator(
        download=download,
        download_repo=dl_repo,
        segment_repo=seg_repo,
        manifest_storage=manifest_storage,
        http_client=http_client,
    )


def test_orchestrator_pause_mid_flight_on_mux_backend_yields_paused_not_cancelled(
    tmp_path: Path,
) -> None:
    server = MockHttpServer()
    server.start()
    try:
        http_client = HttpStreamClient()
        download = Download(
            id=create_download_id(),
            url=DownloadUrl.parse(server.url + "/video"),
            destination_directory=tmp_path,
            filename="mux_pause.mp4",
            companion_audio_url=server.url + "/audio",
        )
        orchestrator = _make_orchestrator(tmp_path, download, http_client)

        t = threading.Thread(target=orchestrator.run)
        t.start()
        orchestrator.request_pause()
        t.join(timeout=5.0)

        status_after_pause = download.status
        assert status_after_pause in (DownloadStatus.PAUSED, DownloadStatus.PAUSING)

        http_client.close()
    finally:
        server.stop()


def test_orchestrator_resumes_mux_backend_download_to_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = MockHttpServer()
    server.start()
    try:
        http_client = HttpStreamClient()
        download = Download(
            id=create_download_id(),
            url=DownloadUrl.parse(server.url + "/video"),
            destination_directory=tmp_path,
            filename="mux_resume.mp4",
            companion_audio_url=server.url + "/audio",
        )
        orchestrator = _make_orchestrator(tmp_path, download, http_client)

        t = threading.Thread(target=orchestrator.run)
        t.start()
        orchestrator.request_pause()
        t.join(timeout=5.0)
        status_after_pause = download.status
        assert status_after_pause in (DownloadStatus.PAUSED, DownloadStatus.PAUSING)
        download.set_status(DownloadStatus.PAUSED)

        def fake_mux(
            _video_path: Path,
            _audio_path: Path,
            output_path: Path,
            _cancel_event: threading.Event | None = None,
        ) -> bool:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(b"muxed-output")
            return True

        monkeypatch.setattr(FFmpegRunner, "mux", staticmethod(fake_mux))

        resumed = DownloadOrchestrator(
            download=download,
            download_repo=orchestrator.download_repo,
            segment_repo=orchestrator.segment_repo,
            manifest_storage=orchestrator.manifest_storage,
            http_client=http_client,
        )
        result = resumed.run()

        assert result is True
        assert download.status == DownloadStatus.COMPLETED
        assert download.final_path.read_bytes() == b"muxed-output"

        http_client.close()
    finally:
        server.stop()


def test_orchestrator_pause_mid_flight_on_hls_backend_yields_paused_not_cancelled(
    tmp_path: Path,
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
        download = Download(
            id=create_download_id(),
            url=DownloadUrl.parse(server.url + "/playlist.m3u8"),
            destination_directory=tmp_path,
            filename="hls_pause.mp4",
        )
        orchestrator = _make_orchestrator(tmp_path, download, http_client)

        t = threading.Thread(target=orchestrator.run)
        t.start()
        orchestrator.request_pause()
        t.join(timeout=5.0)

        status_after_pause = download.status
        assert status_after_pause in (DownloadStatus.PAUSED, DownloadStatus.PAUSING)

        http_client.close()
    finally:
        server.stop()


def test_orchestrator_resumes_hls_backend_download_to_completion(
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
        download = Download(
            id=create_download_id(),
            url=DownloadUrl.parse(server.url + "/playlist.m3u8"),
            destination_directory=tmp_path,
            filename="hls_resume.mp4",
        )
        orchestrator = _make_orchestrator(tmp_path, download, http_client)

        t = threading.Thread(target=orchestrator.run)
        t.start()
        orchestrator.request_pause()
        t.join(timeout=5.0)
        status_after_pause = download.status
        assert status_after_pause in (DownloadStatus.PAUSED, DownloadStatus.PAUSING)
        download.set_status(DownloadStatus.PAUSED)

        def fake_concat(
            _filelist_path: Path,
            output_path: Path,
            _cancel_event: threading.Event | None = None,
        ) -> bool:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(b"concatenated-output")
            return True

        monkeypatch.setattr(FFmpegRunner, "concat", staticmethod(fake_concat))

        resumed = DownloadOrchestrator(
            download=download,
            download_repo=orchestrator.download_repo,
            segment_repo=orchestrator.segment_repo,
            manifest_storage=orchestrator.manifest_storage,
            http_client=http_client,
        )
        result = resumed.run()

        assert result is True
        assert download.status == DownloadStatus.COMPLETED
        assert download.final_path.read_bytes() == b"concatenated-output"

        http_client.close()
    finally:
        server.stop()


def test_orchestrator_pause_mid_flight_on_dash_backend_yields_paused_not_cancelled(
    tmp_path: Path,
) -> None:
    server = MockMediaServer(
        {
            "/manifest.mpd": _DASH_MPD,
            "/init.mp4": b"INIT",
            "/seg1.m4s": b"SEG1",
            "/seg2.m4s": b"SEG2",
            "/seg3.m4s": b"SEG3",
        }
    )
    server.start()
    try:
        http_client = HttpStreamClient()
        download = Download(
            id=create_download_id(),
            url=DownloadUrl.parse(server.url + "/manifest.mpd"),
            destination_directory=tmp_path,
            filename="dash_pause.mp4",
        )
        orchestrator = _make_orchestrator(tmp_path, download, http_client)

        t = threading.Thread(target=orchestrator.run)
        t.start()
        orchestrator.request_pause()
        t.join(timeout=5.0)

        status_after_pause = download.status
        assert status_after_pause in (DownloadStatus.PAUSED, DownloadStatus.PAUSING)

        http_client.close()
    finally:
        server.stop()


def test_orchestrator_resumes_dash_backend_download_to_completion(tmp_path: Path) -> None:
    server = MockMediaServer(
        {
            "/manifest.mpd": _DASH_MPD,
            "/init.mp4": b"INIT",
            "/seg1.m4s": b"SEG1",
            "/seg2.m4s": b"SEG2",
            "/seg3.m4s": b"SEG3",
        }
    )
    server.start()
    try:
        http_client = HttpStreamClient()
        download = Download(
            id=create_download_id(),
            url=DownloadUrl.parse(server.url + "/manifest.mpd"),
            destination_directory=tmp_path,
            filename="dash_resume.mp4",
        )
        orchestrator = _make_orchestrator(tmp_path, download, http_client)

        t = threading.Thread(target=orchestrator.run)
        t.start()
        orchestrator.request_pause()
        t.join(timeout=5.0)
        status_after_pause = download.status
        assert status_after_pause in (DownloadStatus.PAUSED, DownloadStatus.PAUSING)
        download.set_status(DownloadStatus.PAUSED)

        resumed = DownloadOrchestrator(
            download=download,
            download_repo=orchestrator.download_repo,
            segment_repo=orchestrator.segment_repo,
            manifest_storage=orchestrator.manifest_storage,
            http_client=http_client,
        )
        result = resumed.run()

        assert result is True
        assert download.status == DownloadStatus.COMPLETED
        assert download.final_path.read_bytes() == b"INIT" + b"SEG1" + b"SEG2" + b"SEG3"

        http_client.close()
    finally:
        server.stop()
