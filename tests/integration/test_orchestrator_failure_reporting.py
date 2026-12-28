"""Integration test for UI-01: a failed download must report a FAILED status change,
not just an error message, so the UI's own row refreshes without a manual trigger."""

from pathlib import Path

from app.domain.downloads.entities.download import Download
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.value_objects.ids import DownloadId, SegmentId, create_download_id
from app.domain.downloads.value_objects.progress import DownloadProgress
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


class _RecordingReporter:
    def __init__(self) -> None:
        self.status_changes: list[tuple[str, DownloadStatus]] = []
        self.errors: list[tuple[str, str]] = []

    def report_progress(self, download_id: DownloadId, progress: DownloadProgress) -> None:
        pass

    def report_segment_progress(
        self, download_id: DownloadId, segment_id: SegmentId, downloaded_bytes: int, total_bytes: int
    ) -> None:
        pass

    def report_status_change(self, download_id: DownloadId, new_status: DownloadStatus) -> None:
        self.status_changes.append((str(download_id), new_status))

    def report_error(self, download_id: DownloadId, error_message: str) -> None:
        self.errors.append((str(download_id), error_message))


def test_orchestrator_reports_failed_status_change_on_unrecoverable_error(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "test.db"
    engine = create_sqlite_engine(db_path)
    init_database(engine)
    session_factory = create_session_factory(engine)

    dl_repo = SqlDownloadRepository(session_factory)
    seg_repo = SqlSegmentRepository(session_factory, tmp_path / ".pyidm_temp")
    manifest_storage = JsonManifestStorage(tmp_path / ".pyidm_temp")
    http_client = HttpStreamClient(connect_timeout=1.0, read_timeout=1.0)

    download = Download(
        id=create_download_id(),
        # Port 1 is a privileged port nothing listens on; connection is refused
        # immediately, so inspect() raises before any segment/retry loop starts.
        url=DownloadUrl.parse("http://127.0.0.1:1/unreachable.bin"),
        destination_directory=tmp_path,
        filename="unreachable.bin",
    )
    dl_repo.save(download)

    reporter = _RecordingReporter()
    orchestrator = DownloadOrchestrator(
        download=download,
        download_repo=dl_repo,
        segment_repo=seg_repo,
        manifest_storage=manifest_storage,
        http_client=http_client,
        progress_reporter=reporter,
    )

    result = orchestrator.run()

    assert result is False
    assert download.status == DownloadStatus.FAILED
    assert (str(download.id), DownloadStatus.FAILED) in reporter.status_changes
    assert any(download_id == str(download.id) for download_id, _ in reporter.errors)

    http_client.close()
