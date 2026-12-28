"""Unit test: SegmentWorker honors a server's Retry-After header over exponential backoff."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx

from app.domain.downloads.entities.segment import DownloadSegment
from app.domain.downloads.value_objects.byte_range import ByteRange
from app.domain.downloads.value_objects.ids import create_download_id, create_segment_id
from app.domain.downloads.value_objects.retry_policy import RetryPolicy
from app.engine.workers.segment_worker import SegmentWorker


class _RateLimitedThenSuccessClient:
    """Fakes one 429 (with a near-zero Retry-After) followed by a successful stream."""

    def __init__(self, payload: bytes) -> None:
        self._payload = payload
        self.calls = 0

    def stream_range(self, **kwargs: object) -> Iterator[bytes]:
        self.calls += 1
        if self.calls == 1:
            request = httpx.Request("GET", "https://example.com/file.bin")
            response = httpx.Response(429, headers={"Retry-After": "0"}, request=request)
            raise httpx.HTTPStatusError("rate limited", request=request, response=response)
        yield self._payload


def test_segment_worker_uses_retry_after_instead_of_full_exponential_backoff(
    tmp_path: Path,
) -> None:
    payload = b"x" * 10
    client = _RateLimitedThenSuccessClient(payload)

    segment = DownloadSegment(
        id=create_segment_id(),
        download_id=create_download_id(),
        segment_index=0,
        byte_range=ByteRange(start=0, end=9),
        temp_file_path=tmp_path / "segment_000.part",
    )

    # A large base delay: if Retry-After were ignored, this run would take ~10s+.
    retry_policy = RetryPolicy(max_attempts=3, base_delay_seconds=10.0, jitter=False)

    worker = SegmentWorker(
        segment=segment,
        url="https://example.com/file.bin",
        http_client=client,  # type: ignore[arg-type]
        cancel_event=threading.Event(),
        pause_event=threading.Event(),
        progress_callback=lambda seg_id, n: None,
        retry_policy=retry_policy,
    )

    start = time.monotonic()
    result = worker.run()
    elapsed = time.monotonic() - start

    assert result is True
    assert client.calls == 2
    assert elapsed < 5.0, "worker waited the full exponential backoff instead of Retry-After=0"
