"""Integration tests for DownloadOrchestrator, RecoveryManager, and QueueManager."""

import threading
from pathlib import Path

from app.domain.downloads.entities.download import Download
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.value_objects.ids import (
    create_download_id,
    create_queue_id,
)
from app.domain.downloads.value_objects.url import DownloadUrl
from app.engine.downloader.orchestrator import DownloadOrchestrator
from app.engine.manager.download_manager import DownloadManager
from app.engine.manager.queue_manager import DownloadQueue, QueueManager
from app.engine.recovery.recovery_manager import RecoveryManager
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


def test_orchestrator_pause_and_recovery(tmp_path: Path) -> None:
    server = MockHttpServer()
    server.start()
    try:
        db_path = tmp_path / "test.db"
        engine = create_sqlite_engine(db_path)
        init_database(engine)
        session_factory = create_session_factory(engine)

        dl_repo = SqlDownloadRepository(session_factory)
        seg_repo = SqlSegmentRepository(session_factory, tmp_path / ".pyidm_temp")
        manifest_storage = JsonManifestStorage(tmp_path / ".pyidm_temp")
        http_client = HttpStreamClient()

        dl_id = create_download_id()
        download = Download(
            id=dl_id,
            url=DownloadUrl.parse(server.url),
            destination_directory=tmp_path,
            filename="pause_test.bin",
            connection_count=4,
        )
        dl_repo.save(download)

        orchestrator = DownloadOrchestrator(
            download=download,
            download_repo=dl_repo,
            segment_repo=seg_repo,
            manifest_storage=manifest_storage,
            http_client=http_client,
        )

        # Trigger pause immediately after start
        t = threading.Thread(target=orchestrator.run)
        t.start()
        orchestrator.request_pause()
        t.join(timeout=5.0)

        assert download.status in (DownloadStatus.PAUSED, DownloadStatus.PAUSING)

        # Test Recovery Manager
        recovery = RecoveryManager(dl_repo, seg_repo, manifest_storage)
        candidates = recovery.scan_and_reconcile()
        assert len(candidates) == 1
        assert candidates[0].download.id == dl_id
        assert candidates[0].is_recoverable is True

        http_client.close()
    finally:
        server.stop()


def test_queue_manager_progression(tmp_path: Path) -> None:
    db_path = tmp_path / "queue_test.db"
    engine = create_sqlite_engine(db_path)
    init_database(engine)
    session_factory = create_session_factory(engine)

    dl_repo = SqlDownloadRepository(session_factory)
    seg_repo = SqlSegmentRepository(session_factory, tmp_path / ".pyidm_temp")
    manifest_storage = JsonManifestStorage(tmp_path / ".pyidm_temp")
    http_client = HttpStreamClient()

    dl_mgr = DownloadManager(
        download_repo=dl_repo,
        segment_repo=seg_repo,
        manifest_storage=manifest_storage,
        http_client=http_client,
        max_active_downloads=2,
    )

    queue_mgr = QueueManager(dl_mgr, dl_repo, max_global_concurrent=2)
    q_id = create_queue_id()
    queue = DownloadQueue(id=q_id, name="Default")

    dl_id1 = create_download_id()
    dl1 = Download(
        id=dl_id1,
        url=DownloadUrl.parse("https://example.com/item1.zip"),
        destination_directory=tmp_path,
        filename="item1.zip",
    )
    dl_repo.save(dl1)
    queue.add_download(dl_id1)

    queue_mgr.register_queue(queue)
    queue_mgr.start_queue(q_id)

    # Queue should detect pending and attempt dispatch
    dispatched = queue_mgr.tick()
    assert dispatched == 1
    assert dl_mgr.get_active_count() <= 1

    http_client.close()


def test_queue_enforces_per_queue_limit_and_skips_paused(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from app.domain.downloads.entities.download import Download
    from app.domain.downloads.enums.download_status import DownloadStatus
    from app.domain.downloads.value_objects.ids import create_download_id, create_queue_id
    from app.domain.downloads.value_objects.url import DownloadUrl
    from app.engine.manager.queue_manager import DownloadQueue, QueueManager, QueueStatus

    dl1 = Download(id=create_download_id(), url=DownloadUrl.parse("https://example.com/1.bin"), destination_directory=tmp_path, filename="1.bin", status=DownloadStatus.QUEUED)
    dl2 = Download(id=create_download_id(), url=DownloadUrl.parse("https://example.com/2.bin"), destination_directory=tmp_path, filename="2.bin", status=DownloadStatus.QUEUED)
    dl3 = Download(id=create_download_id(), url=DownloadUrl.parse("https://example.com/3.bin"), destination_directory=tmp_path, filename="3.bin", status=DownloadStatus.PAUSED)

    store = {dl1.id: dl1, dl2.id: dl2, dl3.id: dl3}
    repo = MagicMock()
    repo.get_by_id.side_effect = (
        lambda did: store.get(did)  # pyrefly: ignore[implicit-any-lambda]
    )

    dm = MagicMock()
    dm.get_active_count.return_value = 0
    dm.is_active.return_value = False
    dm.start_download.return_value = True

    qm = QueueManager(download_manager=dm, download_repo=repo, max_global_concurrent=5)
    q = DownloadQueue(id=create_queue_id(), name="Limited", status=QueueStatus.RUNNING, max_concurrent=1)
    q.add_download(dl1.id)
    q.add_download(dl2.id)
    q.add_download(dl3.id)
    qm.register_queue(q)

    dispatched = qm.tick()
    assert dispatched == 1
    dm.start_download.assert_called_once_with(dl1.id)

    # Paused download is never auto-dispatched even with available slots
    dl1.status = DownloadStatus.COMPLETED
    dl2.status = DownloadStatus.COMPLETED
    dm.start_download.reset_mock()
    assert qm.tick() == 0
    dm.start_download.assert_not_called()


def test_queue_manager_enqueue_adds_to_queue_and_ticks_immediately() -> None:
    from unittest.mock import MagicMock

    from app.domain.downloads.entities.download import Download
    from app.domain.downloads.enums.download_status import DownloadStatus
    from app.domain.downloads.value_objects.ids import create_download_id, create_queue_id
    from app.domain.downloads.value_objects.url import DownloadUrl
    from app.engine.manager.queue_manager import DownloadQueue, QueueManager, QueueStatus

    dl = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/f.bin"),
        destination_directory=Path("."),
        filename="f.bin",
        status=DownloadStatus.PENDING,
    )
    repo = MagicMock()
    repo.get_by_id.return_value = dl

    dm = MagicMock()
    dm.get_active_count.return_value = 0
    dm.is_active.return_value = False
    dm.start_download.return_value = True

    qm = QueueManager(download_manager=dm, download_repo=repo, max_global_concurrent=5)
    q = DownloadQueue(id=create_queue_id(), name="Default", status=QueueStatus.RUNNING)
    qm.register_queue(q)

    assert qm.enqueue(dl.id, q.id) is True
    assert dl.id in q.download_ids
    # enqueue() ticks immediately rather than waiting for the scheduler interval
    dm.start_download.assert_called_once_with(dl.id)


def test_pause_queue_skips_verifying_and_assembling_downloads() -> None:
    """Regression test for NEW-3 (independent-verification finding, 2026-12-29):
    `pause_queue()`'s VERIFYING/ASSEMBLING skip (part of DEC-4's own approved
    scope for AR-13) had zero test coverage anywhere in the repository."""
    from unittest.mock import MagicMock

    from app.domain.downloads.entities.download import Download
    from app.domain.downloads.enums.download_status import DownloadStatus
    from app.domain.downloads.value_objects.ids import create_download_id, create_queue_id
    from app.domain.downloads.value_objects.url import DownloadUrl
    from app.engine.manager.queue_manager import DownloadQueue, QueueManager, QueueStatus

    dl_downloading = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/downloading.bin"),
        destination_directory=Path("."),
        filename="downloading.bin",
        status=DownloadStatus.DOWNLOADING,
    )
    dl_verifying = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/verifying.bin"),
        destination_directory=Path("."),
        filename="verifying.bin",
        status=DownloadStatus.VERIFYING,
    )
    dl_assembling = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/assembling.bin"),
        destination_directory=Path("."),
        filename="assembling.bin",
        status=DownloadStatus.ASSEMBLING,
    )
    store = {dl_downloading.id: dl_downloading, dl_verifying.id: dl_verifying, dl_assembling.id: dl_assembling}
    repo = MagicMock()
    repo.get_by_id.side_effect = lambda did: store.get(did)  # pyrefly: ignore[implicit-any-lambda]

    dm = MagicMock()
    qm = QueueManager(download_manager=dm, download_repo=repo, max_global_concurrent=5)
    q = DownloadQueue(id=create_queue_id(), name="Finalizing", status=QueueStatus.RUNNING)
    q.add_download(dl_downloading.id)
    q.add_download(dl_verifying.id)
    q.add_download(dl_assembling.id)
    qm.register_queue(q)

    qm.pause_queue(q.id)

    assert q.status is QueueStatus.PAUSED
    dm.pause_download.assert_called_once_with(dl_downloading.id)


def test_queue_manager_enqueue_rejects_unknown_queue() -> None:
    from unittest.mock import MagicMock

    from app.domain.downloads.value_objects.ids import create_download_id, create_queue_id
    from app.engine.manager.queue_manager import QueueManager

    dm = MagicMock()
    repo = MagicMock()
    qm = QueueManager(download_manager=dm, download_repo=repo)

    assert qm.enqueue(create_download_id(), create_queue_id()) is False
    dm.start_download.assert_not_called()
