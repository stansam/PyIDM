"""Tests for DownloadRegistrationService (ARCH-04): the shared logic behind
every download-creation entry point (Add Download dialog, browser confirmation
dialog, browser REST API auto-accept, native-messaging standalone fallback)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.application.download_registration_service import DownloadRegistrationService
from app.domain.downloads.entities.download import Download
from app.domain.downloads.enums.category import DownloadCategory
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.value_objects.headers import HttpHeaders
from app.domain.downloads.value_objects.ids import create_queue_id
from app.domain.downloads.value_objects.url import DownloadUrl
from app.domain.exceptions.domain_errors import DuplicateDownloadError


def _service(repo: MagicMock, queue_manager: MagicMock | None = None) -> DownloadRegistrationService:
    return DownloadRegistrationService(
        download_repo=repo,
        queue_manager=queue_manager or MagicMock(),
        default_queue_id=create_queue_id(),
    )


def test_register_resolves_filename_and_dedupes_against_existing_downloads(tmp_path: Path) -> None:
    repo = MagicMock()
    no_existing_downloads: list[Download] = []
    repo.get_all.return_value = no_existing_downloads
    service = _service(repo)

    download = service.register(
        DownloadUrl.parse("https://example.com/file.zip"),
        None,
        tmp_path,
        connection_count=4,
    )

    assert download.filename == "file.zip"
    repo.save.assert_called_once_with(download)


def test_register_with_resolve_filename_false_uses_suggested_name_verbatim(tmp_path: Path) -> None:
    repo = MagicMock()
    no_existing_downloads: list[Download] = []
    repo.get_all.return_value = no_existing_downloads
    service = _service(repo)

    download = service.register(
        DownloadUrl.parse("https://example.com/file.zip"),
        "already-finalized-name.zip",
        tmp_path,
        connection_count=4,
        resolve_filename=False,
    )

    assert download.filename == "already-finalized-name.zip"


def test_register_carries_full_rich_metadata_onto_the_download(tmp_path: Path) -> None:
    repo = MagicMock()
    no_existing_downloads: list[Download] = []
    repo.get_all.return_value = no_existing_downloads
    service = _service(repo)

    download = service.register(
        DownloadUrl.parse("https://example.com/video.m3u8"),
        "video.mp4",
        tmp_path,
        connection_count=4,
        custom_headers=HttpHeaders({"Referer": "https://example.com"}),
        category=DownloadCategory.VIDEOS,
        media_type="HLS",
        variant={"id": "720p"},
        companion_audio_url="https://example.com/audio.m4a",
        is_live=True,
        codecs="avc1",
        resolve_filename=False,
    )

    assert download.category == DownloadCategory.VIDEOS
    assert download.media_type == "HLS"
    assert download.variant == {"id": "720p"}
    assert download.companion_audio_url == "https://example.com/audio.m4a"
    assert download.is_live is True
    assert download.codecs == "avc1"
    assert download.custom_headers.get("referer") == "https://example.com"


def test_register_enqueues_through_the_queue_manager_not_directly(tmp_path: Path) -> None:
    repo = MagicMock()
    no_existing_downloads: list[Download] = []
    repo.get_all.return_value = no_existing_downloads
    queue_manager = MagicMock()
    default_queue_id = create_queue_id()
    service = DownloadRegistrationService(
        download_repo=repo, queue_manager=queue_manager, default_queue_id=default_queue_id
    )

    download = service.register(
        DownloadUrl.parse("https://example.com/file.zip"),
        "file.zip",
        tmp_path,
        connection_count=4,
        resolve_filename=False,
    )

    queue_manager.enqueue.assert_called_once_with(download.id, default_queue_id)


def test_register_interactive_duplicate_check_raises_on_collision(tmp_path: Path) -> None:
    from app.domain.downloads.entities.download import Download
    from app.domain.downloads.value_objects.ids import create_download_id

    existing = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/other.zip"),
        destination_directory=tmp_path,
        filename="file.zip",
        status=DownloadStatus.DOWNLOADING,
    )
    repo = MagicMock()
    repo.get_all.return_value = [existing]
    service = _service(repo)

    with pytest.raises(DuplicateDownloadError) as exc_info:
        service.register(
            DownloadUrl.parse("https://example.com/file.zip"),
            "file.zip",
            tmp_path,
            connection_count=4,
            resolve_filename=False,
        )

    assert exc_info.value.existing is existing
    repo.save.assert_not_called()


def test_register_non_interactive_duplicate_check_proceeds_anyway(tmp_path: Path) -> None:
    from app.domain.downloads.entities.download import Download
    from app.domain.downloads.value_objects.ids import create_download_id

    existing = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/other.zip"),
        destination_directory=tmp_path,
        filename="file.zip",
        status=DownloadStatus.DOWNLOADING,
    )
    repo = MagicMock()
    repo.get_all.return_value = [existing]
    service = _service(repo)

    download = service.register(
        DownloadUrl.parse("https://example.com/file.zip"),
        "file.zip",
        tmp_path,
        connection_count=4,
        resolve_filename=False,
        interactive_duplicate_check=False,
    )

    repo.save.assert_called_once_with(download)
