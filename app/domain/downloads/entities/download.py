"""Download entity representing an active, paused, or completed download aggregate."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from app.domain.downloads.enums.category import DownloadCategory
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.enums.failure_category import FailureCategory
from app.domain.downloads.enums.strategy import DownloadStrategy
from app.domain.downloads.services.state_validator import DownloadStateValidator
from app.domain.downloads.value_objects.headers import HttpHeaders
from app.domain.downloads.value_objects.ids import DownloadId, QueueId
from app.domain.downloads.value_objects.progress import DownloadProgress
from app.domain.downloads.value_objects.retry_policy import RetryPolicy
from app.domain.downloads.value_objects.speed import DownloadSpeed
from app.domain.downloads.value_objects.url import DownloadUrl
from app.domain.exceptions.domain_errors import InvalidTransitionError
from app.shared.constants import DEFAULT_CONNECTIONS_PER_DOWNLOAD
from app.shared.types import Priority

logger = logging.getLogger(__name__)


@dataclass
class Download:
    """Aggregate root for a download task."""

    id: DownloadId
    url: DownloadUrl
    destination_directory: Path
    filename: str
    status: DownloadStatus = field(default=DownloadStatus.PENDING)
    strategy: DownloadStrategy | None = None
    total_size: int = -1
    downloaded_bytes: int = 0
    connection_count: int = DEFAULT_CONNECTIONS_PER_DOWNLOAD
    priority: Priority = Priority.NORMAL
    category: DownloadCategory = DownloadCategory.OTHER
    queue_id: QueueId | None = None
    retry_policy: RetryPolicy = field(default_factory=RetryPolicy)
    custom_headers: HttpHeaders = field(default_factory=HttpHeaders)
    speed_limit_bps: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    content_type: str | None = None
    expected_checksum: str | None = None
    checksum_algo: str | None = None
    error_message: str | None = None
    error_category: FailureCategory | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    started_at: datetime | None = None
    completed_at: datetime | None = None
    # S22A: Rich metadata for HLS/DASH/live streams
    media_type: str | None = None
    variant: dict[str, object] | None = None
    companion_audio_url: str | None = None
    is_live: bool = False
    codecs: str | None = None

    def transition_to(self, new_status: DownloadStatus) -> None:
        """Validate and apply a state machine transition."""
        DownloadStateValidator.validate(self.status, new_status)
        self.status = new_status

    def set_status(self, new_status: DownloadStatus) -> None:
        """Apply a status change, validating via transition_to() when possible.

        Internal engine bookkeeping (orchestrator progress, recovery scans, the
        UI's mirror of an already-decided remote status) must keep working even
        if a not-yet-enumerated edge case makes the transition table reject it
        (e.g. a pause requested mid-inspect, or two signals racing). Falling
        back to a direct assignment there preserves this method's pre-ARCH-01
        behavior exactly, while the warning gives visibility into exactly the
        cases the transition table doesn't yet model, instead of silently
        bypassing validation everywhere as before.
        """
        try:
            self.transition_to(new_status)
        except InvalidTransitionError:
            logger.warning(
                "Illegal status transition %s -> %s for download %s; "
                "forcing status directly (ARCH-01 safety net)",
                self.status.value,
                new_status.value,
                self.id,
            )
            self.status = new_status

    def recover_to_paused(self) -> None:
        """Safely transition to PAUSED during recovery, handling all valid source states.
        
        This method handles recovery-specific state transitions that may not be valid
        in normal operation but are needed to safely recover from a crash.
        """
        # Define valid recovery paths to PAUSED
        recovery_paths: dict[DownloadStatus, list[DownloadStatus]] = {
            DownloadStatus.DOWNLOADING: [DownloadStatus.PAUSING, DownloadStatus.PAUSED],
            DownloadStatus.PAUSING: [DownloadStatus.PAUSED],
            DownloadStatus.PAUSED: [],
            DownloadStatus.QUEUED: [DownloadStatus.PENDING],  # Reset to PENDING
            DownloadStatus.INSPECTING: [DownloadStatus.PENDING],  # Reset to PENDING
            DownloadStatus.RESUMING: [DownloadStatus.DOWNLOADING, DownloadStatus.PAUSING, DownloadStatus.PAUSED],
            # A crash during VERIFYING means the final file was never actually
            # assembled or validated (that only happens in ASSEMBLING, afterward).
            # Recover to PAUSED, same as ASSEMBLING, rather than claiming COMPLETED
            # with no check that the output file exists (STORE-01): a future Resume
            # re-runs assembly/validation for real before it can become COMPLETED.
            DownloadStatus.VERIFYING: [DownloadStatus.ASSEMBLING, DownloadStatus.PAUSED],
            DownloadStatus.ASSEMBLING: [DownloadStatus.PAUSED],  # Assembly was interrupted, go to PAUSED
        }
        
        path = recovery_paths.get(self.status, [])
        if not path:
            # For COMPLETED, FAILED, CANCELLED - already in terminal state
            # Don't change status
            return
        
        # Follow the valid path
        for next_status in path:
            self.transition_to(next_status)

    def refresh_link(self, new_url: DownloadUrl) -> None:
        """Replace the source URL, e.g. after the original link expired or broke.

        Clears the stored ETag/Last-Modified so the next resume validates against
        the new URL's current representation instead of comparing it to the old
        link's. Downloaded bytes and segment layout are left untouched so an
        in-progress download can continue from where it left off.
        """
        self.url = new_url
        self.etag = None
        self.last_modified = None

    def mark_failed(self, message: str, category: FailureCategory) -> None:
        self.error_message = message
        self.error_category = category
        self.transition_to(DownloadStatus.FAILED)

    def mark_completed(self, completed_at: datetime | None = None) -> None:
        self.completed_at = completed_at or datetime.now(UTC)
        self.transition_to(DownloadStatus.COMPLETED)

    @property
    def final_path(self) -> Path:
        """Resolved target path for the finished file."""
        return self.destination_directory / self.filename

    @property
    def progress_ratio(self) -> float:
        """Progress as a ratio 0.0-1.0. Returns 1.0 for completed, 0.0 for unknown size."""
        if self.total_size > 0:
            return max(0.0, min(1.0, self.downloaded_bytes / self.total_size))
        if self.status == DownloadStatus.COMPLETED:
            return 1.0
        return 0.0

    @property
    def is_active(self) -> bool:
        """True if the download is actively occupying execution bandwidth."""
        return self.status in (
            DownloadStatus.DOWNLOADING,
            DownloadStatus.PAUSING,
            DownloadStatus.RESUMING,
            DownloadStatus.INSPECTING,
            DownloadStatus.VERIFYING,
            DownloadStatus.ASSEMBLING,
        )

    def to_progress(self, current_speed_bps: float = 0.0) -> DownloadProgress:
        """Create a progress value object snapshot."""
        eta: float | None = None
        if self.total_size > 0 and current_speed_bps > 0:
            remaining = max(0, self.total_size - self.downloaded_bytes)
            eta = remaining / current_speed_bps

        return DownloadProgress(
            downloaded_bytes=self.downloaded_bytes,
            total_bytes=self.total_size if self.total_size >= 0 else None,
            speed=DownloadSpeed(current_speed_bps),
            eta_seconds=eta,
        )
