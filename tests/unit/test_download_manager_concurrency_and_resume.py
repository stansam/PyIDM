"""Unit tests for DownloadManager's concurrency cap (QUEUE-01) and resume_download (QUEUE-02)."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.domain.downloads.entities.download import Download
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.value_objects.ids import create_download_id
from app.domain.downloads.value_objects.url import DownloadUrl
from app.engine.manager.download_manager import DownloadManager


def _make_manager(download: Download, max_active_downloads: int = 3) -> tuple[DownloadManager, MagicMock]:
    repo = MagicMock()
    repo.get_by_id.return_value = download
    manager = DownloadManager(
        download_repo=repo,
        segment_repo=MagicMock(),
        manifest_storage=MagicMock(),
        http_client=MagicMock(),
        max_active_downloads=max_active_downloads,
    )
    return manager, repo


def _download(status: DownloadStatus) -> Download:
    return Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/file.zip"),
        destination_directory=Path("/tmp"),
        filename="file.zip",
        status=status,
    )


def test_start_download_refuses_once_active_count_reaches_cap() -> None:
    dl = _download(DownloadStatus.PENDING)
    manager, _repo = _make_manager(dl, max_active_downloads=2)

    # Simulate 2 already-active orchestrators (without spawning real threads).
    manager._active_orchestrators[create_download_id()] = MagicMock()
    manager._active_orchestrators[create_download_id()] = MagicMock()

    assert manager.start_download(dl.id) is False


def test_start_download_allows_below_cap() -> None:
    dl = _download(DownloadStatus.PENDING)
    manager, _repo = _make_manager(dl, max_active_downloads=2)

    manager._active_orchestrators[create_download_id()] = MagicMock()

    assert manager.start_download(dl.id) is True
    assert dl.id in manager._active_orchestrators


def test_resume_download_rejects_completed() -> None:
    dl = _download(DownloadStatus.COMPLETED)
    manager, repo = _make_manager(dl)
    assert manager.resume_download(dl.id) is False
    repo.save.assert_not_called()


def test_resume_download_rejects_cancelled() -> None:
    dl = _download(DownloadStatus.CANCELLED)
    manager, repo = _make_manager(dl)
    assert manager.resume_download(dl.id) is False
    repo.save.assert_not_called()


def test_resume_download_rejects_already_downloading() -> None:
    dl = _download(DownloadStatus.DOWNLOADING)
    manager, repo = _make_manager(dl)
    assert manager.resume_download(dl.id) is False
    repo.save.assert_not_called()


def test_resume_download_transitions_paused_to_resuming_then_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dl = _download(DownloadStatus.PAUSED)
    manager, repo = _make_manager(dl)
    start_download_mock = MagicMock(return_value=True)
    monkeypatch.setattr(manager, "start_download", start_download_mock)

    assert manager.resume_download(dl.id) is True
    assert dl.status == DownloadStatus.RESUMING
    repo.save.assert_called_once_with(dl)
    start_download_mock.assert_called_once_with(dl.id)


def test_resume_download_allows_failed_without_transition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dl = _download(DownloadStatus.FAILED)
    manager, repo = _make_manager(dl)
    start_download_mock = MagicMock(return_value=True)
    monkeypatch.setattr(manager, "start_download", start_download_mock)

    assert manager.resume_download(dl.id) is True
    assert dl.status == DownloadStatus.FAILED  # untouched; start_download owns the real transition
    repo.save.assert_not_called()
    start_download_mock.assert_called_once_with(dl.id)


# ARCH-01: start_download() must walk a download into a status from which the
# orchestrator can legally reach DOWNLOADING, no matter which resting state it
# was called from (a fresh PENDING download, one resumed after FAILED/PAUSED).
def test_promote_to_startable_pending_becomes_queued() -> None:
    dl = _download(DownloadStatus.PENDING)
    manager, _repo = _make_manager(dl)
    assert manager._promote_to_startable(dl) is True
    assert dl.status == DownloadStatus.QUEUED


def test_promote_to_startable_failed_becomes_queued_via_pending() -> None:
    dl = _download(DownloadStatus.FAILED)
    manager, _repo = _make_manager(dl)
    assert manager._promote_to_startable(dl) is True
    assert dl.status == DownloadStatus.QUEUED


def test_promote_to_startable_paused_becomes_resuming() -> None:
    dl = _download(DownloadStatus.PAUSED)
    manager, _repo = _make_manager(dl)
    assert manager._promote_to_startable(dl) is True
    assert dl.status == DownloadStatus.RESUMING


def test_promote_to_startable_passthrough_for_already_startable_statuses() -> None:
    for status in (
        DownloadStatus.QUEUED,
        DownloadStatus.RESUMING,
        DownloadStatus.DOWNLOADING,
        DownloadStatus.INSPECTING,
    ):
        dl = _download(status)
        manager, _repo = _make_manager(dl)
        assert manager._promote_to_startable(dl) is True
        assert dl.status == status


def test_promote_to_startable_refuses_terminal_cancelled() -> None:
    dl = _download(DownloadStatus.CANCELLED)
    manager, _repo = _make_manager(dl)
    assert manager._promote_to_startable(dl) is False
    assert dl.status == DownloadStatus.CANCELLED


def test_start_download_refuses_cancelled_download_without_crashing() -> None:
    dl = _download(DownloadStatus.CANCELLED)
    manager, repo = _make_manager(dl)
    assert manager.start_download(dl.id) is False
    assert dl.id not in manager._active_orchestrators
