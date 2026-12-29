"""Regression test for AR-3's idempotent-cancel guard.

`request_cancel()` already transitions an active download straight to CANCELLED
(a legal table transition from every active status). The orchestrator's own
"confirm cancelled" call sites - reached moments later once the backend/worker
loop notices `cancel_event` and unwinds - used to redundantly call
`set_status(CANCELLED)` again. Since CANCELLED has no self-transition in the
table (terminal, empty allowed-set), every single cancellation logged a
spurious "Illegal status transition CANCELLED -> CANCELLED" warning and bypassed
the validator via set_status()'s direct-assignment fallback. The guard at both
call sites skips the redundant confirmation when status is already CANCELLED.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.domain.downloads.entities.download import Download
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.value_objects.ids import create_download_id
from app.domain.downloads.value_objects.url import DownloadUrl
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


def test_standard_engine_path_cancel_confirmation_is_idempotent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    server = MockHttpServer()
    server.start()
    try:
        http_client = HttpStreamClient()
        download = Download(
            id=create_download_id(),
            url=DownloadUrl.parse(server.url),
            destination_directory=tmp_path,
            filename="cancel_confirm.bin",
            connection_count=1,
        )
        orchestrator = _make_orchestrator(tmp_path, download, http_client)

        # Cancel racing in right as the worker pool finishes: request_cancel()
        # already drives status straight to CANCELLED; the orchestrator's own
        # post-loop "confirm cancelled" check must be a true no-op.
        from app.engine.workers.segment_worker import SegmentWorker

        real_execute_workers = orchestrator._worker_pool.execute_workers

        def execute_workers_then_cancel(workers: list[SegmentWorker]) -> list[bool]:
            result = real_execute_workers(workers)
            orchestrator.request_cancel()
            return result

        orchestrator._worker_pool.execute_workers = execute_workers_then_cancel  # type: ignore[method-assign]

        with caplog.at_level("WARNING"):
            result = orchestrator.run()

        assert result is False
        assert download.status == DownloadStatus.CANCELLED
        assert "Illegal status transition" not in caplog.text

        http_client.close()
    finally:
        server.stop()


def test_specialized_backend_path_cancel_confirmation_is_idempotent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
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
            filename="dash_cancel_confirm.mp4",
            # QUEUED -> DOWNLOADING is a legal transition; starting from the
            # default PENDING would trip an unrelated pre-existing
            # PENDING -> DOWNLOADING warning (present in other orchestrator
            # tests too) that has nothing to do with the guard under test.
            status=DownloadStatus.QUEUED,
        )
        orchestrator = _make_orchestrator(tmp_path, download, http_client)

        # By the time the backend would start fetching segments, the orchestrator
        # has already transitioned status to DOWNLOADING (a legal transition).
        # Simulate a cancel request arriving right at that point - after
        # DOWNLOADING, before the backend reports a result - so status is
        # already CANCELLED (set by request_cancel()) once the orchestrator's
        # own "confirm cancelled" branch runs moments later.
        def fake_fetch_segments(*_args: object, **_kwargs: object) -> object:
            orchestrator.request_cancel()
            from app.engine.backends.base import BackendResult

            return BackendResult.CANCELLED

        monkeypatch.setattr(
            "app.engine.backends.dash_fetch.fetch_segments", fake_fetch_segments
        )

        with caplog.at_level("WARNING"):
            result = orchestrator.run()

        assert result is False
        assert download.status == DownloadStatus.CANCELLED
        assert "Illegal status transition" not in caplog.text

        http_client.close()
    finally:
        server.stop()
