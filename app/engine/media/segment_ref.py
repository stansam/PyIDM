"""Reference to one fetchable segment of an HLS media playlist or DASH representation."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class MediaSegmentRef:
    """One discrete, individually-fetchable piece of an HLS/DASH media stream.

    Distinct from `DownloadSegment` (`app/domain/downloads/entities/segment.py`),
    which models a byte-range slice of one big progressive file for the
    standard engine — this models one of many small, separately-addressed
    files (or byte ranges within DASH's `SegmentBase` indexing) that must be
    fetched and concatenated in order to reconstruct an HLS/DASH stream.
    """

    index: int
    url: str
    duration_sec: float | None = None
    byte_range: tuple[int, int] | None = None
    is_init_segment: bool = False
