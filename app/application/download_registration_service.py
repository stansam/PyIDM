"""Application-layer service consolidating the three places that used to each
hand-roll "resolve filename -> build Download -> save -> start" independently
(the Add Download dialog / browser confirmation dialog via window.py, the
browser REST API's auto-accept branch in server.py, and the native-messaging
host's standalone fallback in native_host.py) — ARCH-04.

Deliberately Qt-free so server.py and native_host.py (the latter a separate
OS subprocess with no QApplication) can depend on it without pulling in
PySide6.
"""

from __future__ import annotations

from pathlib import Path

from app.domain.downloads.entities.download import Download
from app.domain.downloads.enums.category import DownloadCategory
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.interfaces.repositories import DownloadRepository
from app.domain.downloads.services.filename_resolver import FilenameResolver
from app.domain.downloads.value_objects.headers import HttpHeaders
from app.domain.downloads.value_objects.ids import QueueId, create_download_id
from app.domain.downloads.value_objects.url import DownloadUrl
from app.domain.exceptions.domain_errors import DuplicateDownloadError
from app.engine.manager.queue_manager import QueueManager


class DownloadRegistrationService:
    """Builds, persists and queues a new Download the same way for every
    entry point, so none of them can drift out of sync with each other again."""

    def __init__(
        self,
        download_repo: DownloadRepository,
        queue_manager: QueueManager,
        default_queue_id: QueueId,
    ) -> None:
        self._download_repo = download_repo
        self._queue_manager = queue_manager
        self._default_queue_id = default_queue_id

    @staticmethod
    def find_active_duplicate(
        repo: DownloadRepository, destination_directory: Path, filename: str
    ) -> Download | None:
        """Find an existing non-terminal download that targets the same final
        path. Two concurrent orchestrators writing to the same destination
        file would corrupt each other's output, so callers should confirm
        with the user before adding a second download that collides with an
        active/pending one."""
        target = destination_directory / filename
        for existing in repo.get_all():
            if existing.final_path == target and existing.status not in (
                DownloadStatus.COMPLETED,
                DownloadStatus.CANCELLED,
                DownloadStatus.FAILED,
            ):
                return existing
        return None

    def register(
        self,
        url: DownloadUrl,
        suggested_filename: str | None,
        destination_dir: Path,
        *,
        connection_count: int,
        custom_headers: HttpHeaders | None = None,
        category: DownloadCategory = DownloadCategory.OTHER,
        media_type: str | None = None,
        variant: dict[str, object] | None = None,
        companion_audio_url: str | None = None,
        is_live: bool = False,
        codecs: str | None = None,
        resolve_filename: bool = True,
        interactive_duplicate_check: bool = True,
    ) -> Download:
        """Build, persist and enqueue a new download.

        `resolve_filename` controls whether `suggested_filename` still needs
        the global-uniqueness dedup `FilenameResolver.resolve()` provides
        (the browser REST API and native-messaging paths) or has already
        been finalized by its caller (the confirmation/add dialogs, which do
        their own validation) — these entry points genuinely differ here and
        this preserves both instead of silently unifying them.

        `interactive_duplicate_check` raises `DuplicateDownloadError` when a
        non-terminal download already targets the same destination path, so
        a UI caller can prompt the user and retry with it set to False to
        force the add through. The non-interactive callers (the REST API and
        native-messaging host, which have no one to prompt) pass False to
        register unconditionally, matching their existing behavior.
        """
        if resolve_filename:
            existing_names = {d.filename for d in self._download_repo.get_all()}
            filename = FilenameResolver.resolve(suggested_filename, url, existing_names)
        else:
            filename = suggested_filename or "download.bin"

        if interactive_duplicate_check:
            duplicate = self.find_active_duplicate(self._download_repo, destination_dir, filename)
            if duplicate is not None:
                raise DuplicateDownloadError(duplicate)

        download = Download(
            id=create_download_id(),
            url=url,
            destination_directory=destination_dir,
            filename=filename,
            custom_headers=custom_headers or HttpHeaders(),
            connection_count=connection_count,
            category=category,
            media_type=media_type,
            variant=variant,
            companion_audio_url=companion_audio_url,
            is_live=is_live,
            codecs=codecs,
        )

        self._download_repo.save(download)
        self._queue_manager.enqueue(download.id, self._default_queue_id)
        return download
