"""Regression test for AR-3: a pause request racing in during ASSEMBLING must not
turn a fully, correctly assembled download into a false FAILED.

Before the fix, `Download.set_status(PAUSING)` fell back to an unvalidated direct
assignment when called from ASSEMBLING (not a legal table transition), and the
orchestrator's subsequent `mark_completed()` then found status==PAUSING instead
of ASSEMBLING, raised `InvalidTransitionError`, and the exception handler recorded
the download as FAILED even though the file was already fully and correctly
assembled on disk.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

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
from tests.fixtures.mock_http_server import MockHttpHandler, MockHttpServer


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


def test_pause_racing_in_during_assembling_still_completes(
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
            filename="pause_race.bin",
            connection_count=1,
        )
        orchestrator = _make_orchestrator(tmp_path, download, http_client)

        # Simulate a user clicking Pause the instant after the orchestrator has
        # entered ASSEMBLING but before assembly has actually finished: wrap the
        # real assembler so the pause request races in right before it runs.
        real_assemble = orchestrator._assembler.assemble

        def assemble_with_late_pause_race(*args: Any, **kwargs: Any) -> Path:
            orchestrator.request_pause()
            assert download.status == DownloadStatus.PAUSING
            result: Path = real_assemble(*args, **kwargs)
            return result

        orchestrator._assembler.assemble = assemble_with_late_pause_race  # type: ignore[method-assign]

        with caplog.at_level("INFO"):
            result = orchestrator.run()

        # The late pause must be honored as "completed", not turned into a
        # false FAILED: the assembled file was already correct and complete.
        assert result is True
        assert download.status == DownloadStatus.COMPLETED
        assert download.error_message is None
        assert download.final_path.exists()
        assert download.final_path.stat().st_size == len(MockHttpHandler.payload)
        assert "honoring it as completed" in caplog.text

        http_client.close()
    finally:
        server.stop()


def test_pause_racing_in_during_assembling_leaves_no_illegal_transition_exception(
    tmp_path: Path,
) -> None:
    """The reassertion must happen before mark_completed() is called, not by
    letting mark_completed() raise and fall into the FAILED path."""
    server = MockHttpServer()
    server.start()
    try:
        http_client = HttpStreamClient()
        download = Download(
            id=create_download_id(),
            url=DownloadUrl.parse(server.url),
            destination_directory=tmp_path,
            filename="pause_race2.bin",
            connection_count=1,
        )
        orchestrator = _make_orchestrator(tmp_path, download, http_client)
        real_assemble = orchestrator._assembler.assemble

        def assemble_with_late_pause_race(*args: Any, **kwargs: Any) -> Path:
            orchestrator.request_pause()
            result: Path = real_assemble(*args, **kwargs)
            return result

        orchestrator._assembler.assemble = assemble_with_late_pause_race  # type: ignore[method-assign]

        result = orchestrator.run()

        assert result is True
        assert download.status != DownloadStatus.FAILED
        assert download.error_category is None

        http_client.close()
    finally:
        server.stop()
