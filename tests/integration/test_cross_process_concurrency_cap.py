"""Reproduction/regression test for AR-1 (DEC-3): the concurrency cap must hold
across two independent processes sharing one SQLite database, not just within
a single process's in-memory bookkeeping.

`DownloadManager.start_download()` used to gate solely on
`len(self._active_orchestrators) >= self.max_active_downloads`, a plain
in-process dict. Two real-world processes build their own `Container` (and
therefore their own `DownloadManager`) against the very same SQLite file: the
GUI (`app/main.py`) and the browser-extension native-messaging host
(`app/infrastructure/browser/host_cli.py`). Each one's dict starts at 0, so
both could independently decide there was room and start a download,
together exceeding `max_concurrent_downloads`. This test builds two real
`Container` instances against one shared temp-dir SQLite file and has both
race to start a download at effectively the same time, asserting the
DB-wide active count never exceeds the configured cap of 1.
"""

import threading
from pathlib import Path

from app.application.container import Container
from app.domain.downloads.entities.download import Download
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.value_objects.ids import DownloadId, create_download_id
from app.domain.downloads.value_objects.url import DownloadUrl
from app.infrastructure.configuration.app_settings import AppSettings
from app.infrastructure.persistence.database import (
    create_session_factory,
    create_sqlite_engine,
    init_database,
)
from app.infrastructure.persistence.repositories import SqlDownloadRepository
from tests.fixtures.mock_http_server import MockHttpServer


def test_two_containers_sharing_one_db_never_exceed_the_concurrency_cap(
    tmp_path: Path,
) -> None:
    server = MockHttpServer()
    server.start()
    try:
        shared_db = tmp_path / "shared.db"
        shared_temp = tmp_path / "temp"

        container_a = Container(
            AppSettings(
                download_dir=tmp_path / "downloads_a",
                temp_dir=shared_temp,
                db_path=shared_db,
                max_concurrent_downloads=1,
            )
        )
        container_b = Container(
            AppSettings(
                download_dir=tmp_path / "downloads_b",
                temp_dir=shared_temp,
                db_path=shared_db,
                max_concurrent_downloads=1,
            )
        )
        try:
            dl_a = Download(
                id=create_download_id(),
                url=DownloadUrl.parse(server.url),
                destination_directory=container_a.settings.download_dir,
                filename="race_a.bin",
            )
            dl_b = Download(
                id=create_download_id(),
                url=DownloadUrl.parse(server.url),
                destination_directory=container_b.settings.download_dir,
                filename="race_b.bin",
            )
            # Both containers share the same `downloads` table (same db file),
            # so either repo can see both rows -- this mirrors the GUI and the
            # native-messaging host both writing to ~/.pyidm/pyidm.db.
            container_a.download_repo.save(dl_a)
            container_a.download_repo.save(dl_b)

            results: dict[str, bool] = {}
            barrier = threading.Barrier(2)

            def start_in(container: Container, download_id: DownloadId, key: str) -> None:
                barrier.wait()
                results[key] = container.download_manager.start_download(download_id)

            t_a = threading.Thread(target=start_in, args=(container_a, dl_a.id, "a"))
            t_b = threading.Thread(target=start_in, args=(container_b, dl_b.id, "b"))
            t_a.start()
            t_b.start()
            t_a.join(timeout=10)
            t_b.join(timeout=10)

            assert not t_a.is_alive() and not t_b.is_alive()

            # With max_concurrent_downloads=1, only one of the two concurrent
            # start_download() calls may have won the cross-process claim.
            assert sum(1 for started in results.values() if started) == 1

            # The DB-wide truth (visible identically from either process's repo,
            # since they share one file) must match: never more than the cap.
            active_from_a = container_a.download_repo.get_active()
            active_from_b = container_b.download_repo.get_active()
            assert len(active_from_a) <= 1
            assert len(active_from_b) <= 1
            assert [d.id for d in active_from_a] == [d.id for d in active_from_b]
        finally:
            container_a.queue_manager.stop_scheduler()
            container_b.queue_manager.stop_scheduler()
            container_a.http_client.close()
            container_b.http_client.close()
    finally:
        server.stop()


def test_a_paused_download_does_not_permanently_block_the_concurrency_cap(
    tmp_path: Path,
) -> None:
    """Regression test for AR-16 (independent-verification finding, 2026-12-29).

    `try_claim_active_slot()`'s count originally reused `_ACTIVE_STATUSES`,
    which includes PAUSED -- so once any single download was paused (ordinary
    user action, no crash involved), it permanently occupied a concurrency-cap
    slot system-wide, and no other download could ever start again until that
    one was resumed or cancelled. This asserts a PAUSED download does not
    count against the cap: with one PAUSED download already on file and a cap
    of 1, claiming a slot for a second, unrelated download must still succeed.
    """
    engine = create_sqlite_engine(tmp_path / "paused_cap.db")
    init_database(engine)
    session_factory = create_session_factory(engine)
    repo = SqlDownloadRepository(session_factory)

    paused = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/paused.bin"),
        destination_directory=tmp_path,
        filename="paused.bin",
        status=DownloadStatus.PAUSED,
    )
    repo.save(paused)

    other = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/other.bin"),
        destination_directory=tmp_path,
        filename="other.bin",
    )
    repo.save(other)

    claimed = repo.try_claim_active_slot(other.id, DownloadStatus.QUEUED, max_active=1)

    assert claimed is True
    reloaded = repo.get_by_id(other.id)
    assert reloaded is not None
    assert reloaded.status is DownloadStatus.QUEUED
