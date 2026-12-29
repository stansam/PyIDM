"""Per-download orchestrator coordinating inspection, segmentation, workers, and assembly."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime

from app.domain.downloads.entities.download import Download
from app.domain.downloads.entities.segment import DownloadSegment
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.enums.failure_category import FailureCategory
from app.domain.downloads.enums.strategy import DownloadStrategy
from app.domain.downloads.interfaces.progress_reporter import ProgressReporter
from app.domain.downloads.interfaces.repositories import (
    DownloadRepository,
    SegmentRepository,
)
from app.domain.downloads.services.category_classifier import CategoryClassifier
from app.domain.downloads.services.segment_calculator import SegmentCalculator
from app.domain.downloads.value_objects.ids import SegmentId, create_segment_id
from app.engine.assembly.file_assembler import FileAssembler
from app.engine.backends.base import BackendResult
from app.engine.backends.factory import DownloadBackendFactory
from app.engine.monitoring.progress_aggregator import ProgressAggregator
from app.engine.monitoring.token_bucket import TokenBucket
from app.engine.recovery import media_backend_registry
from app.engine.retry.retry_coordinator import ErrorClassifier, RetryCoordinator
from app.engine.validation.download_validator import DownloadValidator
from app.engine.workers.segment_worker import SegmentWorker
from app.engine.workers.worker_pool import WorkerPool
from app.infrastructure.filesystem.manifest_storage import (
    DownloadManifest,
    JsonManifestStorage,
    SegmentRecord,
)
from app.infrastructure.networking.http_stream_client import HttpStreamClient

logger = logging.getLogger(__name__)


class ProgressPersister:
    """Persists download progress periodically during download to prevent data loss on crash."""

    def __init__(
        self,
        segment_repo: SegmentRepository,
        download_repo: DownloadRepository,
        manifest_storage: JsonManifestStorage,
        download: Download,
        interval_chunks: int = 10,
    ) -> None:
        self.segment_repo = segment_repo
        self.download_repo = download_repo
        self.manifest_storage = manifest_storage
        self.download = download
        self.interval_chunks = interval_chunks
        self.chunks_since_save = 0

    def record_chunk(self, segment_id: SegmentId, bytes_written: int) -> None:
        """Record a chunk write and persist if interval reached."""
        self.chunks_since_save += 1
        if self.chunks_since_save >= self.interval_chunks:
            self.persist()
            self.chunks_since_save = 0

    def persist(self) -> None:
        """Save all segments and download aggregate to DB and manifest."""
        try:
            segments = self.segment_repo.get_by_download_id(self.download.id)
            self.segment_repo.save_all(segments)
            # Save download aggregate
            self.download.downloaded_bytes = sum(s.downloaded_bytes for s in segments)
            self.download_repo.save(self.download)
            # Update manifest with current progress
            self._update_manifest(segments)
        except Exception:
            # Don't let persistence failures interrupt the download
            pass

    def _update_manifest(self, segments: list[DownloadSegment]) -> None:
        """Update manifest with current segment progress."""
        try:
            manifest = self.manifest_storage.load(self.download.id)
            if not manifest:
                return
            for seg in segments:
                for mseg in manifest.segments:
                    if mseg.segment_index == seg.segment_index:
                        mseg.downloaded_bytes = seg.downloaded_bytes
                        mseg.status = seg.status.value
                        break
            self.manifest_storage.save(manifest)
        except Exception:
            pass


class DownloadOrchestrator:
    """Manages the full download lifecycle for an individual Download aggregate."""

    def __init__(
        self,
        download: Download,
        download_repo: DownloadRepository,
        segment_repo: SegmentRepository,
        manifest_storage: JsonManifestStorage,
        http_client: HttpStreamClient,
        progress_reporter: ProgressReporter | None = None,
        speed_limiter: TokenBucket | None = None,
        worker_pool: WorkerPool | None = None,
        live_cap_seconds: float | None = None,
    ) -> None:
        self.download = download
        self.download_repo = download_repo
        self.segment_repo = segment_repo
        self.manifest_storage = manifest_storage
        self.http_client = http_client
        self.progress_reporter = progress_reporter
        self.speed_limiter = speed_limiter
        self.live_cap_seconds = live_cap_seconds
        self.per_download_speed_limiter: TokenBucket | None = (
            TokenBucket(float(download.speed_limit_bps)) if download.speed_limit_bps else None
        )

        self.cancel_event = threading.Event()
        self.pause_event = threading.Event()

        self._worker_pool = worker_pool or WorkerPool(max_workers=download.connection_count)
        self._progress_aggregator = ProgressAggregator(download, progress_reporter)
        self._retry_coordinator = RetryCoordinator(self.cancel_event)
        self._assembler = FileAssembler()
        self._progress_persister = ProgressPersister(
            segment_repo, download_repo, manifest_storage, download, interval_chunks=10
        )

    def _make_segment_progress_callback(
        self, segment: DownloadSegment
    ) -> Callable[[SegmentId, int], None]:
        """Build a per-segment worker callback that both persists progress (existing)
        and reports it to the UI for per-segment rendering (UI-03)."""

        def _on_chunk(segment_id: SegmentId, bytes_written: int) -> None:
            self._progress_persister.record_chunk(segment_id, bytes_written)
            if self.progress_reporter:
                self.progress_reporter.report_segment_progress(
                    self.download.id,
                    segment_id,
                    segment.downloaded_bytes,
                    segment.byte_range.length,
                )

        return _on_chunk

    def request_pause(self) -> None:
        """Signal cooperative pause to all active workers."""
        self.pause_event.set()
        self.download.set_status(DownloadStatus.PAUSING)
        self.download_repo.save(self.download)
        if self.progress_reporter:
            self.progress_reporter.report_status_change(self.download.id, DownloadStatus.PAUSING)

    def request_cancel(self) -> None:
        """Signal cancellation to all active workers."""
        self.cancel_event.set()
        self.download.set_status(DownloadStatus.CANCELLED)
        self.download_repo.save(self.download)
        if self.progress_reporter:
            self.progress_reporter.report_status_change(self.download.id, DownloadStatus.CANCELLED)

    def _reassert_status_before_completion(self, expected: DownloadStatus) -> None:
        """Guard the one consequential choke point before mark_completed().

        A pause/cancel request can race in and force the status away from
        `expected` (e.g. to PAUSING) after the work that actually matters -
        the backend execution or the assemble+validate pass - has already
        finished successfully. Regardless of what caused the drift, there is
        nothing left to meaningfully pause or cancel, so the late request is
        honored as "completed" instead of being allowed to turn a fully
        correct result into a false FAILED.

        Assigns `status` directly rather than going through `set_status()`:
        this reassertion is itself always an illegal table edge by
        construction (that is exactly the condition being corrected), so
        routing it through `set_status()`'s ARCH-01 fallback would log a
        WARNING on every occurrence of this expected, already-explained
        race - indistinguishable from a genuine, unexplained illegal
        transition to anyone monitoring warning-level logs.
        """
        if self.download.status != expected:
            logger.info(
                "Download %s: status drifted to %s before mark_completed() "
                "(expected %s) - a pause/cancel request arrived too late to "
                "interrupt an already-successful result; reasserting %s and "
                "honoring it as completed",
                self.download.id,
                self.download.status.value,
                expected.value,
                expected.value,
            )
            self.download.status = expected

    def run(self) -> bool:
        """Execute the download to completion. Returns True if completed."""
        try:
            backend = DownloadBackendFactory.select(self.download)
            if backend is not None:
                self.download.set_status(DownloadStatus.DOWNLOADING)
                self.download.started_at = self.download.started_at or datetime.now(UTC)
                self.download_repo.save(self.download)
                if self.progress_reporter:
                    self.progress_reporter.report_status_change(
                        self.download.id, DownloadStatus.DOWNLOADING
                    )

                # Specialized backends keep their temp dirs beside the final
                # destination rather than under the engine's own central temp
                # dir, so there is no single root to scan for them on an
                # orphan recovery pass (DB row lost entirely). Leave a
                # breadcrumb there pointing at the destination directory.
                media_backend_registry.register(
                    self.manifest_storage.temp_base_dir,
                    self.download.id,
                    self.download.final_path.parent,
                )
                result = backend.execute(
                    self.download,
                    self.cancel_event,
                    self.pause_event,
                    self.http_client,
                    self.progress_reporter,
                    live_cap_seconds=self.live_cap_seconds if self.download.is_live else None,
                )
                if result is BackendResult.COMPLETED:
                    media_backend_registry.unregister(
                        self.manifest_storage.temp_base_dir, self.download.id
                    )
                if result is BackendResult.PAUSED:
                    self.download.set_status(DownloadStatus.PAUSED)
                    self.download_repo.save(self.download)
                    if self.progress_reporter:
                        self.progress_reporter.report_status_change(
                            self.download.id, DownloadStatus.PAUSED
                        )
                    return False
                if result is not BackendResult.COMPLETED:
                    if self.download.status != DownloadStatus.CANCELLED:
                        self.download.set_status(DownloadStatus.CANCELLED)
                    self.download_repo.save(self.download)
                    if self.progress_reporter:
                        self.progress_reporter.report_status_change(
                            self.download.id, DownloadStatus.CANCELLED
                        )
                    return False

                validation = DownloadValidator.validate(
                    self.download, self.download.final_path
                )
                if not validation.ok:
                    raise RuntimeError(validation.reason)

                self._reassert_status_before_completion(DownloadStatus.DOWNLOADING)
                self.download.mark_completed()
                if self.download.final_path.exists():
                    self.download.downloaded_bytes = self.download.final_path.stat().st_size
                    if self.download.total_size <= 0:
                        self.download.total_size = self.download.downloaded_bytes
                self.download_repo.save(self.download)
                self._progress_aggregator.force_emit()
                if self.progress_reporter:
                    self.progress_reporter.report_status_change(
                        self.download.id, DownloadStatus.COMPLETED
                    )
                return True

            # 1. Inspect resource if total size is unknown
            if self.download.total_size <= 0:
                self.download.set_status(DownloadStatus.INSPECTING)
                self.download_repo.save(self.download)
                if self.progress_reporter:
                    self.progress_reporter.report_status_change(
                        self.download.id, DownloadStatus.INSPECTING
                    )

                meta = self.http_client.inspect(self.download.url.raw, self.download.custom_headers)

                if meta.content_length:
                    self.download.total_size = meta.content_length
                self.download.etag = meta.etag
                self.download.last_modified = meta.last_modified
                self.download.content_type = meta.content_type
                self.download.expected_checksum = meta.checksum
                self.download.checksum_algo = meta.checksum_algo

                # Auto-categorize
                self.download.category = CategoryClassifier.classify(
                    meta.content_type, self.download.filename
                )

                if meta.accept_ranges and meta.content_length and meta.content_length > 1_000_000:
                    self.download.strategy = DownloadStrategy.SEGMENTED
                else:
                    self.download.strategy = DownloadStrategy.SINGLE_STREAM

            if self.cancel_event.is_set():
                return False

            # 2. Plan or retrieve segments
            segments = self.segment_repo.get_by_download_id(self.download.id)
            temp_dir = self.manifest_storage.get_manifest_path(self.download.id).parent

            # S35A: Verify temp file integrity on manifest load
            for seg in segments:
                if seg.temp_file_path and seg.temp_file_path.exists() and seg.downloaded_bytes > 0:
                    actual_size = seg.temp_file_path.stat().st_size
                    if actual_size != seg.downloaded_bytes:
                        # Truncate or delete corrupted temp file
                        if actual_size > seg.downloaded_bytes:
                            with open(seg.temp_file_path, "r+b") as f:
                                f.truncate(seg.downloaded_bytes)
                        else:
                            seg.downloaded_bytes = 0
                            seg.temp_file_path.unlink(missing_ok=True)

            if not segments:
                temp_dir.mkdir(parents=True, exist_ok=True)
                if (
                    self.download.strategy == DownloadStrategy.SEGMENTED
                    and self.download.total_size > 0
                ):
                    ranges = SegmentCalculator.calculate(
                        self.download.total_size, self.download.connection_count
                    )
                else:
                    ranges = SegmentCalculator.calculate(self.download.total_size, 1)

                segments = []
                for idx, r in enumerate(ranges):
                    part_file = temp_dir / f"segment_{idx:03d}.part"
                    seg = DownloadSegment(
                        id=create_segment_id(),
                        download_id=self.download.id,
                        segment_index=idx,
                        byte_range=r,
                        temp_file_path=part_file,
                    )
                    segments.append(seg)
                self.segment_repo.save_all(segments)

                # Save initial manifest
                manifest = DownloadManifest(
                    download_id=str(self.download.id),
                    total_size=self.download.total_size,
                    strategy=self.download.strategy.value
                    if self.download.strategy
                    else "SINGLE_STREAM",
                    etag=self.download.etag,
                    last_modified=self.download.last_modified,
                    created_at=datetime.now(UTC).isoformat(),
                    # S32A: Rich metadata
                    media_type=self.download.media_type,
                    variant=self.download.variant,
                    companion_audio_url=self.download.companion_audio_url,
                    is_live=self.download.is_live,
                    codecs=self.download.codecs,
                    segments=[
                        SegmentRecord(
                            id=str(s.id),
                            segment_index=s.segment_index,
                            start_byte=s.byte_range.start,
                            end_byte=s.byte_range.end,
                            downloaded_bytes=s.downloaded_bytes,
                            status=s.status.value,
                            temp_file_path=str(s.temp_file_path) if s.temp_file_path else None,
                        )
                        for s in segments
                    ],
                )
                self.manifest_storage.save(manifest)
            else:
                # S30B: Resume - recalculate ranges preserving existing segment boundaries
                if (
                    self.download.strategy == DownloadStrategy.SEGMENTED
                    and self.download.total_size > 0
                ):
                    ranges = SegmentCalculator.calculate_resume(
                        segments, self.download.total_size, self.download.connection_count
                    )
                    # Update segment byte ranges to match new plan
                    for idx, seg in enumerate(segments):
                        if idx < len(ranges):
                            seg.byte_range = ranges[idx]
                    self.segment_repo.save_all(segments)

            # 3. Transition to DOWNLOADING
            self.download.set_status(DownloadStatus.DOWNLOADING)
            self.download.started_at = self.download.started_at or datetime.now(UTC)
            self.download_repo.save(self.download)
            if self.progress_reporter:
                self.progress_reporter.report_status_change(
                    self.download.id, DownloadStatus.DOWNLOADING
                )

            # 4. Spawn workers
            workers = [
                SegmentWorker(
                    segment=seg,
                    url=self.download.url.raw,
                    http_client=self.http_client,
                    cancel_event=self.cancel_event,
                    pause_event=self.pause_event,
                    progress_callback=self._make_segment_progress_callback(seg),
                    speed_limiter=self.speed_limiter,
                    per_download_speed_limiter=self.per_download_speed_limiter,
                    retry_policy=self.download.retry_policy,
                    custom_headers=self.download.custom_headers,
                    etag=self.download.etag,
                    last_modified=self.download.last_modified,
                )
                for seg in segments
                if not seg.is_complete
            ]

            if workers:
                self._worker_pool.execute_workers(workers)
                # Final persist after all workers complete
                self._progress_persister.persist()
                self.download.downloaded_bytes = sum(s.downloaded_bytes for s in segments)
                self.download_repo.save(self.download)

            # Check pause / cancel
            if self.pause_event.is_set():
                self.download.set_status(DownloadStatus.PAUSED)
                self.download_repo.save(self.download)
                self._progress_aggregator.force_emit()
                if self.progress_reporter:
                    self.progress_reporter.report_status_change(
                        self.download.id, DownloadStatus.PAUSED
                    )
                return False

            if self.cancel_event.is_set():
                if self.download.status != DownloadStatus.CANCELLED:
                    self.download.set_status(DownloadStatus.CANCELLED)
                self.download_repo.save(self.download)
                if self.progress_reporter:
                    self.progress_reporter.report_status_change(
                        self.download.id, DownloadStatus.CANCELLED
                    )
                return False

            # 5. Verify completeness
            if not all(s.is_complete for s in segments):
                raise RuntimeError("Not all segments completed successfully")

            self.download.set_status(DownloadStatus.VERIFYING)
            self.download_repo.save(self.download)
            if self.progress_reporter:
                self.progress_reporter.report_status_change(
                    self.download.id, DownloadStatus.VERIFYING
                )

            # 6. Assemble file
            self.download.set_status(DownloadStatus.ASSEMBLING)
            self.download_repo.save(self.download)
            if self.progress_reporter:
                self.progress_reporter.report_status_change(
                    self.download.id, DownloadStatus.ASSEMBLING
                )

            self._assembler.assemble(
                segments=segments,
                final_destination=self.download.final_path,
                expected_total_size=self.download.total_size,
                expected_checksum=self.download.expected_checksum,
                checksum_algo=self.download.checksum_algo or "sha256",
            )

            validation = DownloadValidator.validate(
                self.download, self.download.final_path
            )
            if not validation.ok:
                raise RuntimeError(validation.reason)

            # 7. Mark COMPLETED
            self._reassert_status_before_completion(DownloadStatus.ASSEMBLING)
            self.download.mark_completed()
            self.download.downloaded_bytes = self.download.total_size
            self.download_repo.save(self.download)
            self._progress_aggregator.force_emit()

            if self.progress_reporter:
                self.progress_reporter.report_status_change(
                    self.download.id, DownloadStatus.COMPLETED
                )

            # Clean up temporary part files and manifest
            for s in segments:
                if s.temp_file_path and s.temp_file_path.exists():
                    s.temp_file_path.unlink()
            self.manifest_storage.delete(self.download.id)

            return True

        except Exception as ex:
            if self.cancel_event.is_set() or self.download.status == DownloadStatus.CANCELLED:
                return False
            cat = ErrorClassifier.classify(ex)
            if cat == FailureCategory.RESOURCE_CHANGED:
                self._reset_after_resource_changed()
            self.download.mark_failed(str(ex), cat)
            self.download_repo.save(self.download)
            if self.progress_reporter:
                self.progress_reporter.report_status_change(self.download.id, DownloadStatus.FAILED)
                self.progress_reporter.report_error(self.download.id, str(ex))
            return False

    def _reset_after_resource_changed(self) -> None:
        """Discard stale segment/manifest state after a resume detected a changed resource.

        The partial bytes on disk can no longer be trusted to belong to the current
        representation, so they are purged; a future resume (plain retry, or after
        Download.refresh_link) starts a full fresh inspect-and-download instead of
        appending at an offset that no longer matches.
        """
        segments = self.segment_repo.get_by_download_id(self.download.id)
        for seg in segments:
            if seg.temp_file_path and seg.temp_file_path.exists():
                seg.temp_file_path.unlink(missing_ok=True)
        self.segment_repo.delete_by_download_id(self.download.id)
        self.manifest_storage.delete(self.download.id)
        self.download.total_size = -1
        self.download.downloaded_bytes = 0
        self.download.etag = None
        self.download.last_modified = None
