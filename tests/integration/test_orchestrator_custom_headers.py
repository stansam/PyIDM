"""Integration test for ENGINE-03: custom_headers must reach segment downloads, not just inspect()."""

from pathlib import Path

from app.domain.downloads.entities.download import Download
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.value_objects.headers import HttpHeaders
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


def test_custom_headers_reach_segment_range_requests_not_only_inspect(tmp_path: Path) -> None:
    server = MockHttpServer()
    server.start()
    MockHttpHandler.received_headers = []
    try:
        db_path = tmp_path / "test.db"
        engine = create_sqlite_engine(db_path)
        init_database(engine)
        session_factory = create_session_factory(engine)

        dl_repo = SqlDownloadRepository(session_factory)
        seg_repo = SqlSegmentRepository(session_factory, tmp_path / ".pyidm_temp")
        manifest_storage = JsonManifestStorage(tmp_path / ".pyidm_temp")
        http_client = HttpStreamClient()

        custom_headers = HttpHeaders({"X-Auth-Token": "secret-123"})
        download = Download(
            id=create_download_id(),
            url=DownloadUrl.parse(server.url),
            destination_directory=tmp_path,
            filename="auth_download.bin",
            connection_count=1,
            custom_headers=custom_headers,
        )
        dl_repo.save(download)

        orchestrator = DownloadOrchestrator(
            download=download,
            download_repo=dl_repo,
            segment_repo=seg_repo,
            manifest_storage=manifest_storage,
            http_client=http_client,
        )
        result = orchestrator.run()

        assert result is True
        assert download.status == DownloadStatus.COMPLETED

        # At least one of the real segment-range GET requests must have carried
        # the custom header, not just the initial inspect() probe.
        assert any(
            h.get("X-Auth-Token") == "secret-123" for h in MockHttpHandler.received_headers
        )

        http_client.close()
    finally:
        server.stop()
        MockHttpHandler.received_headers = []
