"""Unit test for ENGINE-06: SegmentWorker must consume from both the global and
per-download speed limiters when both are present, whichever is stricter wins."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from pathlib import Path

from app.domain.downloads.entities.segment import DownloadSegment
from app.domain.downloads.value_objects.byte_range import ByteRange
from app.domain.downloads.value_objects.ids import create_download_id, create_segment_id
from app.engine.workers.segment_worker import SegmentWorker


class _FakeTokenBucket:
    def __init__(self) -> None:
        self.consumed: list[int] = []

    def consume(self, num_bytes: int) -> None:
        self.consumed.append(num_bytes)


class _FixedPayloadClient:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def stream_range(self, **kwargs: object) -> Iterator[bytes]:
        yield self._payload


def test_segment_worker_consumes_from_both_global_and_per_download_limiters(
    tmp_path: Path,
) -> None:
    payload = b"y" * 10
    client = _FixedPayloadClient(payload)
    global_limiter = _FakeTokenBucket()
    per_download_limiter = _FakeTokenBucket()

    segment = DownloadSegment(
        id=create_segment_id(),
        download_id=create_download_id(),
        segment_index=0,
        byte_range=ByteRange(start=0, end=9),
        temp_file_path=tmp_path / "segment_000.part",
    )

    worker = SegmentWorker(
        segment=segment,
        url="https://example.com/file.bin",
        http_client=client,  # type: ignore[arg-type]
        cancel_event=threading.Event(),
        pause_event=threading.Event(),
        progress_callback=lambda seg_id, n: None,
        speed_limiter=global_limiter,  # type: ignore[arg-type]
        per_download_speed_limiter=per_download_limiter,  # type: ignore[arg-type]
    )

    assert worker.run() is True
    assert global_limiter.consumed == [10]
    assert per_download_limiter.consumed == [10]
