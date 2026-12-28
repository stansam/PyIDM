"""Unit tests for DownloadActionsController.find_active_duplicate (QUEUE-03)."""

from pathlib import Path
from unittest.mock import MagicMock

from app.domain.downloads.entities.download import Download
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.value_objects.ids import create_download_id
from app.domain.downloads.value_objects.url import DownloadUrl
from app.windows.main.controllers.download_actions import DownloadActionsController


def _download(status: DownloadStatus, directory: Path, filename: str) -> Download:
    return Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/x.zip"),
        destination_directory=directory,
        filename=filename,
        status=status,
    )


def test_finds_duplicate_for_active_download_at_same_path(tmp_path: Path) -> None:
    existing = _download(DownloadStatus.DOWNLOADING, tmp_path, "movie.mp4")
    repo = MagicMock()
    repo.get_all.return_value = [existing]

    found = DownloadActionsController.find_active_duplicate(repo, tmp_path, "movie.mp4")

    assert found is existing


def test_ignores_completed_cancelled_and_failed_downloads(tmp_path: Path) -> None:
    repo = MagicMock()
    repo.get_all.return_value = [
        _download(DownloadStatus.COMPLETED, tmp_path, "movie.mp4"),
        _download(DownloadStatus.CANCELLED, tmp_path, "movie.mp4"),
        _download(DownloadStatus.FAILED, tmp_path, "movie.mp4"),
    ]

    found = DownloadActionsController.find_active_duplicate(repo, tmp_path, "movie.mp4")

    assert found is None


def test_ignores_different_destination_path(tmp_path: Path) -> None:
    repo = MagicMock()
    repo.get_all.return_value = [_download(DownloadStatus.PAUSED, tmp_path, "other.mp4")]

    found = DownloadActionsController.find_active_duplicate(repo, tmp_path, "movie.mp4")

    assert found is None
