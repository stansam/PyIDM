"""Integration tests for ENGINE-01: resume-time resource-change detection (If-Range)."""

import time
from pathlib import Path

from app.domain.downloads.entities.download import Download
from app.domain.downloads.entities.segment import DownloadSegment
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.enums.failure_category import FailureCategory
from app.domain.downloads.enums.strategy import DownloadStrategy
from app.domain.downloads.value_objects.byte_range import ByteRange
from app.domain.downloads.value_objects.ids import create_download_id, create_segment_id
from app.domain.downloads.value_objects.url import DownloadUrl
from app.engine.downloader.orchestrator import DownloadOrchestrator
from app.engine.manager.download_manager import DownloadManager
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


def _seed_partial_download(
    tmp_path: Path,
    dl_repo: SqlDownloadRepository,
    seg_repo: SqlSegmentRepository,
    manifest_storage: JsonManifestStorage,
    server_url: str,
    etag: str,
) -> Download:
    """Create a Download + single segment with some bytes already on disk, as if paused."""
    payload_len = len(MockHttpHandler.payload)
    dl_id = create_download_id()
    download = Download(
        id=dl_id,
        url=DownloadUrl.parse(server_url),
        destination_directory=tmp_path,
        filename="resumed.bin",
        connection_count=1,
        total_size=payload_len,
        downloaded_bytes=50_000,
        etag=etag,
        strategy=DownloadStrategy.SINGLE_STREAM,
    )
    dl_repo.save(download)

    temp_dir = manifest_storage.get_manifest_path(dl_id).parent
    temp_dir.mkdir(parents=True, exist_ok=True)
    part_file = temp_dir / "segment_000.part"
    part_file.write_bytes(MockHttpHandler.payload[:50_000])

    seg = DownloadSegment(
        id=create_segment_id(),
        download_id=dl_id,
        segment_index=0,
        byte_range=ByteRange(start=0, end=payload_len - 1),
        temp_file_path=part_file,
        downloaded_bytes=50_000,
    )
    seg_repo.save_all([seg])
    return download


def test_resume_with_unchanged_resource_completes_normally(tmp_path: Path) -> None:
    server = MockHttpServer()
    server.start()
    try:
        MockHttpHandler.etag = '"unchanged-v1"'
        db_path = tmp_path / "test.db"
        engine = create_sqlite_engine(db_path)
        init_database(engine)
        session_factory = create_session_factory(engine)

        dl_repo = SqlDownloadRepository(session_factory)
        seg_repo = SqlSegmentRepository(session_factory, tmp_path / ".pyidm_temp")
        manifest_storage = JsonManifestStorage(tmp_path / ".pyidm_temp")
        http_client = HttpStreamClient()

        download = _seed_partial_download(
            tmp_path, dl_repo, seg_repo, manifest_storage, server.url, MockHttpHandler.etag
        )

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
        assert download.final_path.read_bytes() == MockHttpHandler.payload

        http_client.close()
    finally:
        server.stop()
        MockHttpHandler.etag = '"mock-etag-v1"'


def test_resume_with_changed_resource_fails_safely_and_purges_stale_state(
    tmp_path: Path,
) -> None:
    server = MockHttpServer()
    server.start()
    try:
        MockHttpHandler.etag = '"before-change"'
        db_path = tmp_path / "test.db"
        engine = create_sqlite_engine(db_path)
        init_database(engine)
        session_factory = create_session_factory(engine)

        dl_repo = SqlDownloadRepository(session_factory)
        seg_repo = SqlSegmentRepository(session_factory, tmp_path / ".pyidm_temp")
        manifest_storage = JsonManifestStorage(tmp_path / ".pyidm_temp")
        http_client = HttpStreamClient()

        download = _seed_partial_download(
            tmp_path, dl_repo, seg_repo, manifest_storage, server.url, MockHttpHandler.etag
        )
        dl_id = download.id
        part_file = manifest_storage.get_manifest_path(dl_id).parent / "segment_000.part"
        assert part_file.exists()

        # Resource changes on the server while the download was paused.
        MockHttpHandler.etag = '"after-change"'

        orchestrator = DownloadOrchestrator(
            download=download,
            download_repo=dl_repo,
            segment_repo=seg_repo,
            manifest_storage=manifest_storage,
            http_client=http_client,
        )
        result = orchestrator.run()

        assert result is False
        assert download.status == DownloadStatus.FAILED
        assert download.error_category == FailureCategory.RESOURCE_CHANGED

        # Stale progress/validators are purged so a plain retry starts fresh.
        assert download.total_size == -1
        assert download.downloaded_bytes == 0
        assert download.etag is None
        assert download.last_modified is None
        assert seg_repo.get_by_download_id(dl_id) == []
        assert not part_file.exists()

        # A follow-up resume (unchanged link) now runs as a fresh download and succeeds.
        manager = DownloadManager(
            download_repo=dl_repo,
            segment_repo=seg_repo,
            manifest_storage=manifest_storage,
            http_client=http_client,
        )
        assert manager.start_download(dl_id) is True

        deadline = time.monotonic() + 10.0
        refreshed = dl_repo.get_by_id(dl_id)
        while (
            refreshed is not None
            and refreshed.status
            not in (DownloadStatus.COMPLETED, DownloadStatus.FAILED, DownloadStatus.CANCELLED)
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)
            refreshed = dl_repo.get_by_id(dl_id)

        assert refreshed is not None
        assert refreshed.status == DownloadStatus.COMPLETED
        assert refreshed.final_path.read_bytes() == MockHttpHandler.payload

        http_client.close()
    finally:
        server.stop()
        MockHttpHandler.etag = '"mock-etag-v1"'
