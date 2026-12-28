"""Unit tests for DownloadManager.refresh_download_link."""

from pathlib import Path
from unittest.mock import MagicMock

from app.domain.downloads.entities.download import Download
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.value_objects.ids import create_download_id
from app.domain.downloads.value_objects.url import DownloadUrl
from app.engine.manager.download_manager import DownloadManager


def _make_manager(download: Download) -> tuple[DownloadManager, MagicMock]:
    repo = MagicMock()
    repo.get_by_id.return_value = download
    manager = DownloadManager(
        download_repo=repo,
        segment_repo=MagicMock(),
        manifest_storage=MagicMock(),
        http_client=MagicMock(),
    )
    return manager, repo


def test_refresh_download_link_updates_url_and_clears_validators() -> None:
    dl = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/old.zip"),
        destination_directory=Path("/tmp"),
        filename="old.zip",
        status=DownloadStatus.FAILED,
        etag='"stale"',
        last_modified="Mon, 01 Jan 2024 00:00:00 GMT",
        downloaded_bytes=250,
    )
    manager, repo = _make_manager(dl)

    ok = manager.refresh_download_link(dl.id, "https://example.com/new.zip")

    assert ok is True
    assert dl.url.raw == "https://example.com/new.zip"
    assert dl.etag is None
    assert dl.last_modified is None
    assert dl.downloaded_bytes == 250  # partial progress preserved
    repo.save.assert_called_once_with(dl)


def test_refresh_download_link_rejects_invalid_url() -> None:
    dl = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/old.zip"),
        destination_directory=Path("/tmp"),
        filename="old.zip",
        status=DownloadStatus.FAILED,
    )
    manager, repo = _make_manager(dl)

    ok = manager.refresh_download_link(dl.id, "not-a-url")

    assert ok is False
    assert dl.url.raw == "https://example.com/old.zip"
    repo.save.assert_not_called()


def test_refresh_download_link_refuses_while_download_is_active() -> None:
    dl = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/old.zip"),
        destination_directory=Path("/tmp"),
        filename="old.zip",
        status=DownloadStatus.DOWNLOADING,
    )
    manager, repo = _make_manager(dl)
    manager._active_orchestrators[dl.id] = MagicMock()

    ok = manager.refresh_download_link(dl.id, "https://example.com/new.zip")

    assert ok is False
    repo.save.assert_not_called()


def test_refresh_download_link_rejects_completed_download() -> None:
    dl = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/old.zip"),
        destination_directory=Path("/tmp"),
        filename="old.zip",
        status=DownloadStatus.COMPLETED,
    )
    manager, repo = _make_manager(dl)

    ok = manager.refresh_download_link(dl.id, "https://example.com/new.zip")

    assert ok is False
    repo.save.assert_not_called()
