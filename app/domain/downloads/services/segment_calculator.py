"""Segment calculator service partitioning files into byte ranges."""

from __future__ import annotations

from app.domain.downloads.entities.segment import DownloadSegment
from app.domain.downloads.value_objects.byte_range import ByteRange
from app.shared.constants import MIN_SEGMENT_SIZE_BYTES


class SegmentCalculator:
    """Calculates contiguous non-overlapping ByteRanges for multi-connection downloads."""

    @staticmethod
    def calculate(
        total_size: int,
        connection_count: int,
        min_segment_bytes: int = MIN_SEGMENT_SIZE_BYTES,
    ) -> list[ByteRange]:
        """Divide total_size into up to connection_count contiguous ByteRange slices."""
        if total_size <= 0:
            return []

        # If file is too small, use a single range
        if total_size < min_segment_bytes or connection_count <= 1:
            return [ByteRange(start=0, end=total_size - 1)]

        # Determine effective connection count based on minimum segment size
        max_possible_connections = total_size // min_segment_bytes
        effective_connections = min(connection_count, max_possible_connections)
        effective_connections = max(1, effective_connections)

        segment_size = total_size // effective_connections
        ranges: list[ByteRange] = []
        current_start = 0

        for i in range(effective_connections):
            if i == effective_connections - 1:
                # Last segment absorbs any remaining bytes
                ranges.append(ByteRange(start=current_start, end=total_size - 1))
            else:
                current_end = current_start + segment_size - 1
                ranges.append(ByteRange(start=current_start, end=current_end))
                current_start = current_end + 1

        return ranges

    @staticmethod
    def calculate_resume(
        existing_segments: list[DownloadSegment],
        total_size: int,
        connection_count: int,
        min_segment_bytes: int = MIN_SEGMENT_SIZE_BYTES,
    ) -> list[ByteRange]:
        """
        Calculate ranges for resume, preserving existing segment boundaries.
        Only creates new ranges for incomplete segments.
        """
        if total_size <= 0:
            return []

        # Map existing segments by index
        existing_by_index = {seg.segment_index: seg for seg in existing_segments}
        max_index = max(existing_by_index.keys()) if existing_by_index else -1

        # If we have a complete set of segments that cover the file, return them as-is
        if existing_by_index:
            # Check if existing segments cover the full range
            sorted_segs = sorted(existing_by_index.values(), key=lambda s: s.segment_index)
            if (
                sorted_segs[0].byte_range.start == 0
                and sorted_segs[-1].byte_range.end == total_size - 1
            ):
                # Verify contiguity
                contiguous = True
                for i in range(len(sorted_segs) - 1):
                    if sorted_segs[i].byte_range.end + 1 != sorted_segs[i + 1].byte_range.start:
                        contiguous = False
                        break
                if contiguous:
                    return [seg.byte_range for seg in sorted_segs]

        # Otherwise, calculate fresh ranges but preserve boundaries of complete segments
        complete_segments = {idx: seg for idx, seg in existing_by_index.items() if seg.is_complete}

        # If we have complete segments covering the start, resume from the first incomplete
        if complete_segments:
            last_complete_idx = max(complete_segments.keys())
            resume_from = last_complete_idx + 1
            if resume_from > max_index:
                # All existing segments are complete - nothing to do
                return [
                    seg.byte_range
                    for seg in sorted(complete_segments.values(), key=lambda s: s.segment_index)
                ]

            # Calculate remaining size
            remaining_start = complete_segments[last_complete_idx].byte_range.end + 1
            remaining_size = total_size - remaining_start
            if remaining_size <= 0:
                return [
                    seg.byte_range
                    for seg in sorted(complete_segments.values(), key=lambda s: s.segment_index)
                ]

            # Calculate ranges for remaining portion
            remaining_ranges = SegmentCalculator.calculate(
                remaining_size, connection_count, min_segment_bytes
            )
            # Offset the ranges
            offset_ranges = [
                ByteRange(start=r.start + remaining_start, end=r.end + remaining_start)
                for r in remaining_ranges
            ]
            complete_ranges = [
                seg.byte_range
                for seg in sorted(complete_segments.values(), key=lambda s: s.segment_index)
            ]
            return complete_ranges + offset_ranges

        # No complete segments - fall back to fresh calculation
        return SegmentCalculator.calculate(total_size, connection_count, min_segment_bytes)
