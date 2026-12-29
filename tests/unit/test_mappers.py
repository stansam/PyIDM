"""Unit tests for ModelMapper: MAPPER-01 timezone round-trip correctness."""

from datetime import UTC, datetime
from pathlib import Path

from app.domain.downloads.entities.download import Download
from app.domain.downloads.entities.segment import DownloadSegment
from app.domain.downloads.value_objects.byte_range import ByteRange
from app.domain.downloads.value_objects.ids import create_download_id, create_segment_id
from app.domain.downloads.value_objects.retry_policy import RetryPolicy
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


def test_download_rich_metadata_round_trips_at_defaults() -> None:
    """F1: media_type/variant/companion_audio_url/is_live/codecs/expected_checksum/
    checksum_algo/retry_policy must survive a model round-trip even when left at
    their dataclass defaults (None/False/default RetryPolicy)."""
    download = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/file.bin"),
        destination_directory=Path("/tmp"),
        filename="file.bin",
    )

    model = ModelMapper.to_download_model(download)
    restored = ModelMapper.to_download_entity(model)

    assert restored.media_type is None
    assert restored.variant is None
    assert restored.companion_audio_url is None
    assert restored.is_live is False
    assert restored.codecs is None
    assert restored.expected_checksum is None
    assert restored.checksum_algo is None
    assert restored.retry_policy == RetryPolicy()


def test_download_rich_metadata_round_trips_when_populated() -> None:
    """F1: same fields must survive the round-trip with real, non-default values -
    this is the data MuxBackend selection, YouTube/DASH variant choice, live-duration
    capping and checksum verification all depend on after a DB reload."""
    custom_retry_policy = RetryPolicy(
        max_attempts=9,
        base_delay_seconds=2.5,
        max_delay_seconds=120.0,
        multiplier=3.0,
        jitter=False,
    )
    download = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/stream.m3u8"),
        destination_directory=Path("/tmp"),
        filename="stream.mp4",
        retry_policy=custom_retry_policy,
        media_type="video/mp4",
        variant={"height": 1080, "fps": 60, "label": "1080p60"},
        companion_audio_url="https://example.com/audio.m4a",
        is_live=True,
        codecs="avc1.640028,mp4a.40.2",
        expected_checksum="deadbeef" * 8,
        checksum_algo="sha256",
    )

    model = ModelMapper.to_download_model(download)
    restored = ModelMapper.to_download_entity(model)

    assert restored.media_type == "video/mp4"
    assert restored.variant == {"height": 1080, "fps": 60, "label": "1080p60"}
    assert restored.companion_audio_url == "https://example.com/audio.m4a"
    assert restored.is_live is True
    assert restored.codecs == "avc1.640028,mp4a.40.2"
    assert restored.expected_checksum == "deadbeef" * 8
    assert restored.checksum_algo == "sha256"
    assert restored.retry_policy == custom_retry_policy


def test_download_retry_policy_falls_back_to_default_on_corrupt_json() -> None:
    """Mirrors the custom_headers error-tolerance pattern: corrupt retry_policy
    JSON must not raise, and must fall back to a default RetryPolicy."""
    download = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/file.bin"),
        destination_directory=Path("/tmp"),
        filename="file.bin",
    )
    model = ModelMapper.to_download_model(download)
    model.retry_policy = "{not valid json"

    restored = ModelMapper.to_download_entity(model)

    assert restored.retry_policy == RetryPolicy()


def test_download_variant_falls_back_to_none_on_corrupt_json() -> None:
    """Mirrors the custom_headers error-tolerance pattern: corrupt variant JSON
    must not raise, and must fall back to None rather than a partial/garbage dict."""
    download = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("https://example.com/file.bin"),
        destination_directory=Path("/tmp"),
        filename="file.bin",
    )
    model = ModelMapper.to_download_model(download)
    model.variant = "[not an object"

    restored = ModelMapper.to_download_entity(model)

    assert restored.variant is None
