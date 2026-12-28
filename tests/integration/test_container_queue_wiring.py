"""Integration test for QUEUE-01: Container now wires a running default queue
and scheduler instead of leaving QueueManager registered but inert."""

import time
from pathlib import Path

from app.application.container import Container
from app.domain.downloads.entities.download import Download
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.interfaces.repositories import DownloadRepository
from app.domain.downloads.value_objects.ids import DownloadId, create_download_id
from app.domain.downloads.value_objects.url import DownloadUrl
from app.engine.manager.queue_manager import QueueStatus
from app.infrastructure.configuration.app_settings import AppSettings
from tests.fixtures.mock_http_server import MockHttpHandler, MockHttpServer


def _wait_for_terminal_status(
    repo: DownloadRepository, dl_id: DownloadId, timeout: float = 10.0
) -> Download:
    deadline = time.monotonic() + timeout
    dl = repo.get_by_id(dl_id)
    while (
        dl is not None
        and dl.status not in (DownloadStatus.COMPLETED, DownloadStatus.FAILED, DownloadStatus.CANCELLED)
        and time.monotonic() < deadline
    ):
        time.sleep(0.05)
        dl = repo.get_by_id(dl_id)
    assert dl is not None
    return dl


def test_container_registers_and_starts_a_default_queue(tmp_path: Path) -> None:
    settings = AppSettings(
        download_dir=tmp_path / "downloads",
        temp_dir=tmp_path / "temp",
        db_path=tmp_path / "wiring_test.db",
    )
    container = Container(settings)
    try:
        queue = container.queue_manager.get_queue(container.default_queue_id)
        assert queue is not None
        assert queue.status == QueueStatus.RUNNING
        assert queue.max_concurrent == settings.max_concurrent_downloads

        # The scheduler thread was actually started, not just constructed.
        assert container.queue_manager._scheduler_thread is not None
        assert container.queue_manager._scheduler_thread.is_alive()
    finally:
        container.queue_manager.stop_scheduler()
        container.http_client.close()


def test_enqueued_download_is_dispatched_through_the_queue_without_direct_start(
    tmp_path: Path,
) -> None:
    server = MockHttpServer()
    server.start()
    try:
        settings = AppSettings(
            download_dir=tmp_path / "downloads",
            temp_dir=tmp_path / "temp",
            db_path=tmp_path / "wiring_test2.db",
        )
        container = Container(settings)
        try:
            dl = Download(
                id=create_download_id(),
                url=DownloadUrl.parse(server.url),
                destination_directory=settings.download_dir,
                filename="queued_output.bin",
            )
            container.download_repo.save(dl)

            # Note: start_download() is never called directly here.
            assert container.queue_manager.enqueue(dl.id, container.default_queue_id) is True

            finished = _wait_for_terminal_status(container.download_repo, dl.id)
            assert finished.status == DownloadStatus.COMPLETED
            assert finished.final_path.read_bytes() == MockHttpHandler.payload
        finally:
            container.queue_manager.stop_scheduler()
            container.http_client.close()
    finally:
        server.stop()


def test_concurrency_cap_is_enforced_for_queued_downloads(tmp_path: Path) -> None:
    server = MockHttpServer()
    server.start()
    try:
        settings = AppSettings(
            download_dir=tmp_path / "downloads",
            temp_dir=tmp_path / "temp",
            db_path=tmp_path / "wiring_test3.db",
            max_concurrent_downloads=1,
        )
        container = Container(settings)
        try:
            downloads = [
                Download(
                    id=create_download_id(),
                    url=DownloadUrl.parse(server.url),
                    destination_directory=settings.download_dir,
                    filename=f"cap_test_{i}.bin",
                )
                for i in range(3)
            ]
            for dl in downloads:
                container.download_repo.save(dl)
                container.queue_manager.enqueue(dl.id, container.default_queue_id)

            # Never more than max_concurrent_downloads active at once, even though
            # 3 downloads were enqueued back-to-back.
            assert container.download_manager.get_active_count() <= 1

            for dl in downloads:
                finished = _wait_for_terminal_status(container.download_repo, dl.id)
                assert finished.status == DownloadStatus.COMPLETED
        finally:
            container.queue_manager.stop_scheduler()
            container.http_client.close()
    finally:
        server.stop()
