"""Download queue entity and queue manager controlling download progression."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from enum import StrEnum

from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.interfaces.repositories import DownloadRepository
from app.domain.downloads.value_objects.ids import DownloadId, QueueId
from app.engine.manager.download_manager import DownloadManager
from app.shared.types import Priority


class QueueStatus(StrEnum):
    IDLE = "IDLE"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"


@dataclass
class DownloadQueue:
    """Represents an ordered collection of downloads with concurrency constraints."""

    id: QueueId
    name: str
    status: QueueStatus = QueueStatus.IDLE
    max_concurrent: int = 2
    priority: Priority = Priority.NORMAL
    download_ids: list[DownloadId] = field(default_factory=list)

    def add_download(self, download_id: DownloadId) -> None:
        if download_id not in self.download_ids:
            self.download_ids.append(download_id)

    def remove_download(self, download_id: DownloadId) -> None:
        if download_id in self.download_ids:
            self.download_ids.remove(download_id)


class QueueManager:
    """Manages queue progression, concurrent slot limits, and queue priorities."""

    def __init__(
        self,
        download_manager: DownloadManager,
        download_repo: DownloadRepository,
        max_global_concurrent: int = 3,
    ) -> None:
        self.download_manager = download_manager
        self.download_repo = download_repo
        self.max_global_concurrent = max_global_concurrent

        self._queues: dict[QueueId, DownloadQueue] = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._scheduler_thread: threading.Thread | None = None

    def register_queue(self, queue: DownloadQueue) -> None:
        with self._lock:
            self._queues[queue.id] = queue

    def get_queue(self, queue_id: QueueId) -> DownloadQueue | None:
        with self._lock:
            return self._queues.get(queue_id)

    def enqueue(self, download_id: DownloadId, queue_id: QueueId) -> bool:
        """Add a download to a registered queue so the scheduler can dispatch it.

        Triggers an immediate tick so a free slot is used right away rather than
        waiting for the next scheduler interval.
        """
        with self._lock:
            q = self._queues.get(queue_id)
            if q is None:
                return False
            q.add_download(download_id)
        self.tick()
        return True

    def start_queue(self, queue_id: QueueId) -> None:
        with self._lock:
            q = self._queues.get(queue_id)
            if q:
                q.status = QueueStatus.RUNNING

    def pause_queue(self, queue_id: QueueId) -> None:
        with self._lock:
            q = self._queues.get(queue_id)
            if q:
                q.status = QueueStatus.PAUSED
                for dl_id in q.download_ids:
                    dl = self.download_repo.get_by_id(dl_id)
                    if dl is not None and dl.status in (
                        DownloadStatus.VERIFYING,
                        DownloadStatus.ASSEMBLING,
                    ):
                        # Brief, near-atomic finalization phases: let them
                        # finish rather than forcing a pause mid-flight.
                        continue
                    self.download_manager.pause_download(dl_id)

    def resume_queue(self, queue_id: QueueId) -> None:
        """Resume a paused queue so eligible queued downloads can dispatch."""
        with self._lock:
            q = self._queues.get(queue_id)
            if q:
                q.status = QueueStatus.RUNNING

    def tick(self) -> int:
        """Evaluate running queues and dispatch downloads into open concurrency slots."""
        with self._lock:
            active_count = self.download_manager.get_active_count()
            available_global_slots = max(0, self.max_global_concurrent - active_count)
            if available_global_slots <= 0:
                return 0

            dispatched = 0
            dispatched_ids: set[DownloadId] = set()
            # Sort queues by priority descending
            running_queues = sorted(
                [q for q in self._queues.values() if q.status == QueueStatus.RUNNING],
                key=lambda q: int(q.priority),
                reverse=True,
            )

            for q in running_queues:
                if dispatched >= available_global_slots:
                    break
                if q.max_concurrent <= 0:
                    continue

                queue_active = sum(
                    1
                    for did in q.download_ids
                    if self.download_manager.is_active(did) or did in dispatched_ids
                )
                available_queue_slots = max(0, q.max_concurrent - queue_active)
                if available_queue_slots <= 0:
                    continue

                queue_dispatched = 0
                for dl_id in list(q.download_ids):
                    if dispatched >= available_global_slots or queue_dispatched >= available_queue_slots:
                        break
                    if dl_id in dispatched_ids:
                        continue

                    dl = self.download_repo.get_by_id(dl_id)
                    if dl and dl.status in (
                        DownloadStatus.PENDING,
                        DownloadStatus.QUEUED,
                    ):
                        if self.download_manager.start_download(dl_id):
                            dispatched += 1
                            queue_dispatched += 1
                            dispatched_ids.add(dl_id)

            return dispatched

    def start_scheduler(self, interval_seconds: float = 1.0) -> None:
        """Start background scheduler thread that periodically evaluates queues."""
        with self._lock:
            if self._scheduler_thread and self._scheduler_thread.is_alive():
                return
            self._stop_event.clear()
            self._scheduler_thread = threading.Thread(
                target=self._scheduler_loop,
                args=(interval_seconds,),
                name="PyIDM-QueueScheduler",
                daemon=True,
            )
            self._scheduler_thread.start()

    def stop_scheduler(self) -> None:
        """Stop background scheduler thread."""
        self._stop_event.set()
        with self._lock:
            if self._scheduler_thread and self._scheduler_thread.is_alive():
                self._scheduler_thread.join(timeout=2.0)
                self._scheduler_thread = None

    def _scheduler_loop(self, interval: float) -> None:
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception:
                pass
            self._stop_event.wait(interval)
