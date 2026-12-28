"""Unit tests for ModelMapper: MAPPER-01 timezone round-trip correctness."""

from datetime import UTC, datetime
from pathlib import Path

from app.domain.downloads.entities.download import Download
from app.domain.downloads.entities.segment import DownloadSegment
from app.domain.downloads.value_objects.byte_range import ByteRange
from app.domain.downloads.value_objects.ids import create_download_id, create_segment_id
from app.domain.downloads.value_objects.url import DownloadUrl
from app.infrastructure.persistence.mappers import ModelMapper


def test_download_timestamps_round_trip_as_utc_aware() -> None:
    download = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/file.bin"),
        destination_directory=Path("/tmp"),
        filename="file.bin",
    )
    assert download.created_at.tzinfo is not None

    model = ModelMapper.to_download_model(download)
    restored = ModelMapper.to_download_entity(model)

    assert restored.created_at.tzinfo is not None
    # DB storage truncates to millisecond precision; compare at that resolution.
    assert int(restored.created_at.timestamp() * 1000) == int(
        download.created_at.timestamp() * 1000
    )


def test_download_started_and_completed_at_round_trip_as_utc_aware() -> None:
    download = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/file.bin"),
        destination_directory=Path("/tmp"),
        filename="file.bin",
    )
    download.started_at = datetime.now(UTC)
    download.completed_at = datetime.now(UTC)

    model = ModelMapper.to_download_model(download)
    restored = ModelMapper.to_download_entity(model)

    assert restored.started_at is not None
    assert restored.started_at.tzinfo is not None
    assert int(restored.started_at.timestamp() * 1000) == int(
        download.started_at.timestamp() * 1000
    )
    assert restored.completed_at is not None
    assert restored.completed_at.tzinfo is not None
    assert int(restored.completed_at.timestamp() * 1000) == int(
        download.completed_at.timestamp() * 1000
    )


def test_segment_timestamps_round_trip_as_utc_aware() -> None:
    segment = DownloadSegment(
        id=create_segment_id(),
        download_id=create_download_id(),
        segment_index=0,
        byte_range=ByteRange(start=0, end=999),
    )
    segment.mark_completed()
    assert segment.completed_at is not None
    assert segment.completed_at.tzinfo is not None

    model = ModelMapper.to_segment_model(segment)
    restored = ModelMapper.to_segment_entity(model)

    assert restored.completed_at is not None
    assert restored.completed_at.tzinfo is not None
    assert int(restored.completed_at.timestamp() * 1000) == int(
        segment.completed_at.timestamp() * 1000
    )
