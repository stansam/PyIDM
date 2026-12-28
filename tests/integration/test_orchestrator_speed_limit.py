"""Integration test for ENGINE-06: Download.speed_limit_bps must be honored by the engine."""

from pathlib import Path

from app.domain.downloads.entities.download import Download
from app.domain.downloads.value_objects.ids import create_download_id
from app.domain.downloads.value_objects.url import DownloadUrl
from app.engine.downloader.orchestrator import DownloadOrchestrator
from app.engine.monitoring.token_bucket import TokenBucket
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


def _build_orchestrator(tmp_path: Path, speed_limit_bps: int | None) -> DownloadOrchestrator:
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
        url=DownloadUrl.parse("http://127.0.0.1:1/unused"),
        destination_directory=tmp_path,
        filename="throttled.bin",
        speed_limit_bps=speed_limit_bps,
    )
    dl_repo.save(download)

    return DownloadOrchestrator(
        download=download,
        download_repo=dl_repo,
        segment_repo=seg_repo,
        manifest_storage=manifest_storage,
        http_client=http_client,
    )


def test_orchestrator_builds_per_download_token_bucket_when_speed_limit_set(
    tmp_path: Path,
) -> None:
    orchestrator = _build_orchestrator(tmp_path, speed_limit_bps=500_000)
    assert isinstance(orchestrator.per_download_speed_limiter, TokenBucket)
    assert orchestrator.per_download_speed_limiter.rate == 500_000.0


def test_orchestrator_has_no_per_download_token_bucket_when_speed_limit_unset(
    tmp_path: Path,
) -> None:
    orchestrator = _build_orchestrator(tmp_path, speed_limit_bps=None)
    assert orchestrator.per_download_speed_limiter is None
