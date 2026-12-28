"""Worker pool executing multi-segment downloads concurrently via ThreadPoolExecutor."""

from __future__ import annotations

import concurrent.futures

from app.engine.workers.segment_worker import SegmentWorker


class WorkerPool:
    """Manages execution and lifecycle of SegmentWorkers across a ThreadPoolExecutor."""

    def __init__(self, max_workers: int = 16) -> None:
        self._max_workers = max_workers
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self._max_workers,
            thread_name_prefix="PyIDM-Worker",
        )

    def execute_workers(self, workers: list[SegmentWorker]) -> list[bool]:
        """Submit all workers and wait for their completion or cooperative stop.

        Lets every worker finish before reporting, but if any raised (e.g. a
        non-retryable ResourceChangedError), re-raises that exception afterward
        instead of silently downgrading it to an incomplete-segment result the
        caller can't distinguish from an ordinary pause or cancel.
        """
        futures = [self._executor.submit(w.run) for w in workers]
        results: list[bool] = []
        first_error: Exception | None = None
        for f in futures:
            try:
                results.append(f.result())
            except Exception as exc:
                results.append(False)
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error
        return results

    def shutdown(self, wait: bool = True) -> None:
        """Shutdown worker pool executor."""
        self._executor.shutdown(wait=wait, cancel_futures=True)
