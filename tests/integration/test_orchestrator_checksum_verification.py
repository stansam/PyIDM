"""Integration test for STORE-05: a server-sent Content-MD5 must reach assemble()
and be enforced as a real checksum verification, not silently ignored."""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path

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


def _build_orchestrator(tmp_path: Path, server_url: str) -> DownloadOrchestrator:
    db_path = tmp_path / "test.db"
    engine = create_sqlite_engine(db_path)
    init_database(engine)
    session_factory = create_session_factory(engine)

    dl_repo = SqlDownloadRepository(session_factory)
    seg_repo = SqlSegmentRepository(session_factory, tmp_path / ".pyidm_temp")
    manifest_storage = JsonManifestStorage(tmp_path / ".pyidm_temp")
    http_client = HttpStreamClient()

    download = Download(
        id=create_download_id(),
        url=DownloadUrl.parse(server_url),
        destination_directory=tmp_path,
        filename="checksummed.bin",
        connection_count=1,
    )
    dl_repo.save(download)

    return DownloadOrchestrator(
        download=download,
        download_repo=dl_repo,
        segment_repo=seg_repo,
        manifest_storage=manifest_storage,
        http_client=http_client,
    )


def test_correct_content_md5_reaches_assemble_and_completes(tmp_path: Path) -> None:
    correct_md5 = base64.b64encode(hashlib.md5(MockHttpHandler.payload).digest()).decode()  # noqa: S324
    MockHttpHandler.content_md5 = correct_md5
    server = MockHttpServer()
    server.start()
    try:
        orchestrator = _build_orchestrator(tmp_path, server.url)
        result = orchestrator.run()

        assert result is True
        assert orchestrator.download.status == DownloadStatus.COMPLETED
        assert orchestrator.download.expected_checksum == hashlib.md5(  # noqa: S324
            MockHttpHandler.payload
        ).hexdigest()
        assert orchestrator.download.final_path.read_bytes() == MockHttpHandler.payload

        orchestrator.http_client.close()
    finally:
        MockHttpHandler.content_md5 = None
        server.stop()


def test_wrong_content_md5_fails_the_download_with_a_checksum_mismatch(tmp_path: Path) -> None:
    wrong_md5 = base64.b64encode(b"\x00" * 16).decode()
    MockHttpHandler.content_md5 = wrong_md5
    server = MockHttpServer()
    server.start()
    try:
        orchestrator = _build_orchestrator(tmp_path, server.url)
        result = orchestrator.run()

        assert result is False
        assert orchestrator.download.status == DownloadStatus.FAILED
        assert "checksum" in (orchestrator.download.error_message or "").lower()
        # The corrupted/mismatched assembly must not be left at the final path.
        assert not orchestrator.download.final_path.exists()

        orchestrator.http_client.close()
    finally:
        MockHttpHandler.content_md5 = None
        server.stop()
