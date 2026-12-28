"""Single segment worker executing streaming writes for an assigned byte range."""

from __future__ import annotations

import threading
from collections.abc import Callable

from app.domain.downloads.entities.segment import DownloadSegment
from app.domain.downloads.value_objects.headers import HttpHeaders
from app.domain.downloads.value_objects.ids import SegmentId
from app.domain.downloads.value_objects.retry_policy import RetryPolicy
from app.engine.monitoring.token_bucket import TokenBucket
from app.engine.retry.retry_coordinator import ErrorClassifier, RetryCoordinator
from app.infrastructure.networking.http_stream_client import HttpStreamClient
from app.shared.constants import DEFAULT_CHUNK_SIZE_BYTES


class SegmentWorker:
    """Worker task responsible for downloading one byte-range chunk to disk."""

    def __init__(
        self,
        segment: DownloadSegment,
        url: str,
        http_client: HttpStreamClient,
        cancel_event: threading.Event,
        pause_event: threading.Event,
        progress_callback: Callable[[SegmentId, int], None],
        speed_limiter: TokenBucket | None = None,
        per_download_speed_limiter: TokenBucket | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE_BYTES,
        retry_policy: RetryPolicy | None = None,
        custom_headers: HttpHeaders | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> None:
        self.segment = segment
        self.url = url
        self.http_client = http_client
        self.cancel_event = cancel_event
        self.pause_event = pause_event
        self.progress_callback = progress_callback
        self.speed_limiter = speed_limiter
        self.per_download_speed_limiter = per_download_speed_limiter
        self.chunk_size = chunk_size
        self.retry_policy = retry_policy or RetryPolicy()
        self.custom_headers = custom_headers
        self.etag = etag
        self.last_modified = last_modified
        self._retry_coordinator = RetryCoordinator(cancel_event)

    def run(self) -> bool:
        """Download remaining bytes for the assigned range. Returns True if completed."""
        if self.segment.is_complete:
            return True

        assert self.segment.temp_file_path is not None
        self.segment.temp_file_path.parent.mkdir(parents=True, exist_ok=True)

        end_offset = self.segment.byte_range.end

        attempt = 0
        while not self.cancel_event.is_set():
            if self.segment.temp_file_path.exists():
                actual_size = self.segment.temp_file_path.stat().st_size
                if actual_size < self.segment.downloaded_bytes:
                    self.segment.downloaded_bytes = actual_size
            elif self.segment.downloaded_bytes > 0:
                self.segment.downloaded_bytes = 0

            start_offset = self.segment.current_offset
            if start_offset > end_offset:
                self.segment.mark_completed()
                return True

            mode = (
                "r+b"
                if self.segment.temp_file_path.exists() and self.segment.downloaded_bytes > 0
                else "wb"
            )
            try:
                with open(self.segment.temp_file_path, mode) as f:
                    if mode == "r+b":
                        f.seek(self.segment.downloaded_bytes)

                    stream = self.http_client.stream_range(
                        url=self.url,
                        start_byte=start_offset,
                        end_byte=end_offset,
                        custom_headers=self.custom_headers,
                        chunk_size=self.chunk_size,
                        etag=self.etag,
                        last_modified=self.last_modified,
                    )

                    for chunk in stream:
                        if self.cancel_event.is_set():
                            return False

                        if self.pause_event.is_set():
                            f.flush()
                            return False

                        if self.speed_limiter:
                            self.speed_limiter.consume(len(chunk))
                        if self.per_download_speed_limiter:
                            self.per_download_speed_limiter.consume(len(chunk))

                        f.write(chunk)
                        chunk_len = len(chunk)
                        self.segment.record_progress(chunk_len)
                        self.progress_callback(self.segment.id, chunk_len)

                    f.flush()
                    return self.segment.is_complete

            except Exception as exc:
                category = ErrorClassifier.classify(exc)
                if not self._retry_coordinator.is_retryable(category):
                    raise

                attempt += 1
                if attempt > self.retry_policy.max_attempts:
                    raise

                # Wait with backoff, honoring a server-specified Retry-After when present
                retry_after_sec = ErrorClassifier.extract_retry_after(exc)
                if not self._retry_coordinator.wait_backoff(
                    attempt, self.retry_policy, retry_after_sec=retry_after_sec
                ):
                    return False

                # Recalculate offset after retry
                start_offset = self.segment.current_offset
                if start_offset > end_offset:
                    self.segment.mark_completed()
                    return True

                mode = "r+b"  # Subsequent attempts always append

        return self.segment.is_complete
