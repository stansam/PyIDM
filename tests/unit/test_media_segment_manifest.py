"""Unit tests for MediaSegmentManifest/MediaSegmentManifestStorage (ENGINE-07)."""

from __future__ import annotations

from pathlib import Path

from app.domain.downloads.value_objects.ids import create_download_id
from app.engine.media.media_segment_manifest import (
    MediaSegmentManifest,
    MediaSegmentManifestStorage,
)
from app.engine.media.segment_ref import MediaSegmentRef


def test_save_and_load_round_trips_all_fields(tmp_path: Path) -> None:
    storage = MediaSegmentManifestStorage(tmp_path)
    download_id = create_download_id()
    manifest = MediaSegmentManifest(
        download_id=str(download_id),
        playlist_url="https://example.com/media.m3u8",
        segments=[
            MediaSegmentRef(index=0, url="https://example.com/init.mp4", is_init_segment=True),
            MediaSegmentRef(index=1, url="https://example.com/seg1.ts", duration_sec=6.0),
            MediaSegmentRef(
                index=2, url="https://example.com/single.mp4", byte_range=(1000, 1999)
            ),
        ],
        completed_indices={0, 1},
        is_live=True,
        cumulative_duration_sec=6.0,
    )

    storage.save(manifest)
    loaded = storage.load(download_id)

    assert loaded is not None
    assert loaded.download_id == str(download_id)
    assert loaded.playlist_url == manifest.playlist_url
    assert loaded.completed_indices == {0, 1}
    assert loaded.is_live is True
    assert loaded.cumulative_duration_sec == 6.0
    assert len(loaded.segments) == 3
    assert loaded.segments[2].byte_range == (1000, 1999)
    assert loaded.segments[0].is_init_segment is True


def test_load_missing_manifest_returns_none(tmp_path: Path) -> None:
    storage = MediaSegmentManifestStorage(tmp_path)
    assert storage.load(create_download_id()) is None


def test_pending_segments_excludes_completed(tmp_path: Path) -> None:
    manifest = MediaSegmentManifest(
        download_id=str(create_download_id()),
        playlist_url="https://example.com/media.m3u8",
        segments=[
            MediaSegmentRef(index=0, url="https://example.com/seg0.ts"),
            MediaSegmentRef(index=1, url="https://example.com/seg1.ts"),
        ],
        completed_indices={0},
    )

    pending = manifest.pending_segments()

    assert [s.index for s in pending] == [1]
    assert manifest.is_complete is False


def test_is_complete_true_when_all_segments_done() -> None:
    manifest = MediaSegmentManifest(
        download_id=str(create_download_id()),
        playlist_url="https://example.com/media.m3u8",
        segments=[MediaSegmentRef(index=0, url="https://example.com/seg0.ts")],
        completed_indices={0},
    )

    assert manifest.is_complete is True


def test_mark_complete_persists_and_accumulates_duration(tmp_path: Path) -> None:
    storage = MediaSegmentManifestStorage(tmp_path)
    download_id = create_download_id()
    manifest = MediaSegmentManifest(
        download_id=str(download_id),
        playlist_url="https://example.com/media.m3u8",
        segments=[MediaSegmentRef(index=0, url="https://example.com/seg0.ts", duration_sec=4.0)],
    )
    storage.save(manifest)

    storage.mark_complete(manifest, 0, segment_duration_sec=4.0)

    reloaded = storage.load(download_id)
    assert reloaded is not None
    assert reloaded.completed_indices == {0}
    assert reloaded.cumulative_duration_sec == 4.0


def test_segment_path_and_cleanup(tmp_path: Path) -> None:
    storage = MediaSegmentManifestStorage(tmp_path)
    download_id = create_download_id()
    seg_path = storage.segment_path(download_id, 3)
    seg_path.parent.mkdir(parents=True, exist_ok=True)
    seg_path.write_bytes(b"data")

    assert seg_path.exists()
    storage.cleanup(download_id)
    assert not seg_path.exists()
    assert not storage.get_download_dir(download_id).exists()
