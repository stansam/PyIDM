"""High-level download manager coordinating active orchestrators and worker threads."""

from __future__ import annotations

import threading

from app.domain.downloads.entities.download import Download
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.interfaces.progress_reporter import ProgressReporter
from app.domain.downloads.interfaces.repositories import (
    DownloadRepository,
    SegmentRepository,
)
from app.domain.downloads.value_objects.ids import DownloadId
from app.domain.downloads.value_objects.url import DownloadUrl
from app.domain.exceptions.domain_errors import InvalidTransitionError, InvalidUrlError
from app.engine.downloader.orchestrator import DownloadOrchestrator
from app.engine.monitoring.token_bucket import TokenBucket
from app.infrastructure.filesystem.manifest_storage import JsonManifestStorage
from app.infrastructure.networking.http_stream_client import HttpStreamClient
from app.infrastructure.persistence.repositories import SqlDownloadRepository


class DownloadManager:
    """Central engine manager coordinating downloads, active orchestrators, and concurrency."""

    def __init__(
        self,
        download_repo: DownloadRepository,
        segment_repo: SegmentRepository,
        manifest_storage: JsonManifestStorage,
        http_client: HttpStreamClient,
        progress_reporter: ProgressReporter | None = None,
        max_active_downloads: int = 3,
        global_speed_limit_bps: int | None = None,
        live_stream_max_duration_minutes: int | None = None,
    ) -> None:
        self.download_repo = download_repo
        self.segment_repo = segment_repo
        self.manifest_storage = manifest_storage
        self.http_client = http_client
        self.progress_reporter = progress_reporter
        self.max_active_downloads = max_active_downloads
        self.live_stream_max_duration_minutes = live_stream_max_duration_minutes

        self._active_orchestrators: dict[DownloadId, DownloadOrchestrator] = {}
        self._orchestrator_threads: dict[DownloadId, threading.Thread] = {}
        self._lock = threading.Lock()

        self._speed_limiter: TokenBucket | None = (
            TokenBucket(float(global_speed_limit_bps)) if global_speed_limit_bps else None
        )

    def start_download(self, download_id: DownloadId) -> bool:
        """Start or resume a download task in a background worker thread.

        Refuses to start past `max_active_downloads`; the caller (typically
        QueueManager's scheduler) is expected to retry once a slot frees up.

        The in-memory `_active_orchestrators` count below is only a same-process
        fast-path short-circuit. It cannot see downloads started by another
        process (e.g. the browser-extension native-messaging host) against the
        same shared database, so the authoritative check is the atomic,
        cross-process `try_claim_active_slot()` DB claim further down (AR-1).
        """
        with self._lock:
            if download_id in self._active_orchestrators:
                return False
            if len(self._active_orchestrators) >= self.max_active_downloads:
                return False

            download = self.download_repo.get_by_id(download_id)
            if not download:
                return False
            if not self._promote_to_startable(download):
                return False

            if isinstance(self.download_repo, SqlDownloadRepository):
                if not self.download_repo.try_claim_active_slot(
                    download_id, download.status, self.max_active_downloads
                ):
                    return False
            self.download_repo.save(download)

            orchestrator = DownloadOrchestrator(
                download=download,
                download_repo=self.download_repo,
                segment_repo=self.segment_repo,
                manifest_storage=self.manifest_storage,
                http_client=self.http_client,
                progress_reporter=self.progress_reporter,
                speed_limiter=self._speed_limiter,
                live_cap_seconds=(
                    self.live_stream_max_duration_minutes * 60
                    if self.live_stream_max_duration_minutes
                    else None
                ),
            )

            self._active_orchestrators[download_id] = orchestrator

            thread = threading.Thread(
                target=self._run_orchestrator,
                args=(download_id, orchestrator),
                name=f"PyIDM-Orchestrator-{download_id}",
                daemon=True,
            )
            self._orchestrator_threads[download_id] = thread
            thread.start()
            return True

    def _promote_to_startable(self, download: Download) -> bool:
        """Walk a download into a status from which the orchestrator can legally
        reach DOWNLOADING, regardless of which resting state it was in when
        start_download() was called (a fresh PENDING download, a FAILED or
        PAUSED one being resumed, ...).

        Returns False if no legal path exists (a terminal status), in which
        case the caller should refuse to start rather than force it.
        """
        if download.status in (
            DownloadStatus.QUEUED,
            DownloadStatus.RESUMING,
            DownloadStatus.DOWNLOADING,
            DownloadStatus.INSPECTING,
        ):
            return True
        try:
            if download.status == DownloadStatus.PAUSED:
                download.transition_to(DownloadStatus.RESUMING)
            elif download.status == DownloadStatus.FAILED:
                download.transition_to(DownloadStatus.PENDING)
                download.transition_to(DownloadStatus.QUEUED)
            elif download.status == DownloadStatus.PENDING:
                download.transition_to(DownloadStatus.QUEUED)
            else:
                return False
        except InvalidTransitionError:
            return False
        return True

    def _run_orchestrator(
        self, download_id: DownloadId, orchestrator: DownloadOrchestrator
    ) -> None:
        try:
            orchestrator.run()
        finally:
            with self._lock:
                self._active_orchestrators.pop(download_id, None)
                self._orchestrator_threads.pop(download_id, None)

    def pause_download(self, download_id: DownloadId) -> bool:
        """Signal an active download orchestrator to pause cooperatively."""
        with self._lock:
            orchestrator = self._active_orchestrators.get(download_id)
            if orchestrator:
                orchestrator.request_pause()
                return True
            return False

    def cancel_download(self, download_id: DownloadId) -> bool:
        """Signal an active download orchestrator to cancel, or validate transition if inactive."""
        with self._lock:
            orchestrator = self._active_orchestrators.get(download_id)
            if orchestrator:
                orchestrator.request_cancel()
                return True
            dl = self.download_repo.get_by_id(download_id)
            if not dl:
                return False
            try:
                dl.transition_to(DownloadStatus.CANCELLED)
            except InvalidTransitionError:
                return False
            self.download_repo.save(dl)
            return True

    def refresh_download_link(self, download_id: DownloadId, new_url: str) -> bool:
        """Point a stalled/failed download at a new URL, preserving its partial progress.

        Refuses to act on a download that is currently running; the caller should
        start/resume it afterward if it should continue right away.
        """
        if self.is_active(download_id):
            return False

        dl = self.download_repo.get_by_id(download_id)
        if not dl:
            return False
        if dl.status not in (
            DownloadStatus.FAILED,
            DownloadStatus.PAUSED,
            DownloadStatus.CANCELLED,
            DownloadStatus.PENDING,
        ):
            return False

        try:
            parsed_url = DownloadUrl.parse(new_url)
        except InvalidUrlError:
            return False

        dl.refresh_link(parsed_url)
        self.download_repo.save(dl)
        return True

    def resume_download(self, download_id: DownloadId) -> bool:
        """Explicitly resume a paused, pending, queued, or previously failed download.

        Refuses anything else (COMPLETED, CANCELLED, or already DOWNLOADING/etc.) so a
        stray resume action can't restart a download that isn't actually stalled.
        """
        dl = self.download_repo.get_by_id(download_id)
        if not dl:
            return False
        if dl.status not in (
            DownloadStatus.PENDING,
            DownloadStatus.QUEUED,
            DownloadStatus.PAUSED,
            DownloadStatus.FAILED,
        ):
            return False
        if dl.status == DownloadStatus.PAUSED:
            try:
                dl.transition_to(DownloadStatus.RESUMING)
            except InvalidTransitionError:
                return False
            self.download_repo.save(dl)
        return self.start_download(download_id)

    def is_active(self, download_id: DownloadId) -> bool:
        with self._lock:
            return download_id in self._active_orchestrators

    def get_active_count(self) -> int:
        with self._lock:
            return len(self._active_orchestrators)

    def set_global_speed_limit(self, bps: int | None) -> None:
        """Dynamically update or disable global bandwidth throttling."""
        with self._lock:
            if bps and bps > 0:
                if self._speed_limiter:
                    self._speed_limiter.set_rate(float(bps))
                else:
                    self._speed_limiter = TokenBucket(float(bps))
            else:
                self._speed_limiter = None
