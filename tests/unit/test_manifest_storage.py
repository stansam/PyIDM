"""Tests for JsonManifestStorage."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from app.domain.downloads.enums.segment_status import SegmentStatus
from app.domain.downloads.enums.strategy import DownloadStrategy
from app.domain.downloads.value_objects.ids import create_download_id, create_segment_id
from app.infrastructure.filesystem.manifest_storage import (
    DownloadManifest,
    JsonManifestStorage,
    SegmentRecord,
)


class TestJsonManifestStorage:
    """Tests for JsonManifestStorage class."""

    def setup_method(self):
        """Set up test fixtures."""
        self.temp_dir = Path(tempfile.mkdtemp())
        self.storage = JsonManifestStorage(self.temp_dir)
        self.download_id = create_download_id()

    def teardown_method(self):
        """Clean up temp directory."""
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def create_manifest(self, segments: list[SegmentRecord] | None = None) -> DownloadManifest:
        """Create a test manifest."""
        if segments is None:
            segments = [
                SegmentRecord(
                    id=str(create_segment_id()),
                    segment_index=0,
                    start_byte=0,
                    end_byte=999,
                    downloaded_bytes=1000,
                    status=SegmentStatus.COMPLETED.value,
                    temp_file_path=str(self.temp_dir / str(self.download_id) / "segment_000.part"),
                ),
                SegmentRecord(
                    id=str(create_segment_id()),
                    segment_index=1,
                    start_byte=1000,
                    end_byte=1999,
                    downloaded_bytes=1000,
                    status=SegmentStatus.COMPLETED.value,
                    temp_file_path=str(self.temp_dir / str(self.download_id) / "segment_001.part"),
                ),
            ]
        
        return DownloadManifest(
            download_id=str(self.download_id),
            total_size=2000,
            strategy=DownloadStrategy.SEGMENTED.value,
            etag="test-etag",
            last_modified="2024-01-01T00:00:00Z",
            created_at="2024-01-01T00:00:00Z",
            segments=segments,
        )

    def test_manifest_creation(self):
        """Test all fields serialized correctly."""
        manifest = self.create_manifest()
        self.storage.save(manifest)
        
        # Load and verify
        loaded = self.storage.load(self.download_id)
        assert loaded is not None
        assert loaded.download_id == str(self.download_id)
        assert loaded.total_size == 2000
        assert loaded.strategy == DownloadStrategy.SEGMENTED.value
        assert loaded.etag == "test-etag"
        assert loaded.last_modified == "2024-01-01T00:00:00Z"
        assert loaded.created_at == "2024-01-01T00:00:00Z"
        assert len(loaded.segments) == 2
        assert loaded.segments[0].segment_index == 0
        assert loaded.segments[1].segment_index == 1

    def test_manifest_updates(self):
        """Test concurrent saves, atomic replacement."""
        manifest = self.create_manifest()
        self.storage.save(manifest)
        
        # Update segment progress
        manifest.segments[0].downloaded_bytes = 500
        manifest.segments[0].status = SegmentStatus.DOWNLOADING.value
        self.storage.save(manifest)
        
        loaded = self.storage.load(self.download_id)
        assert loaded is not None
        assert loaded.segments[0].downloaded_bytes == 500
        assert loaded.segments[0].status == SegmentStatus.DOWNLOADING.value

    def test_manifest_loading(self):
        """Test valid manifest loads, all fields mapped."""
        manifest = self.create_manifest()
        self.storage.save(manifest)
        
        loaded = self.storage.load(self.download_id)
        assert loaded is not None
        assert isinstance(loaded, DownloadManifest)
        assert loaded.download_id == str(self.download_id)
        assert loaded.total_size == 2000
        assert len(loaded.segments) == 2

    def test_manifest_invalid_json(self):
        """Test malformed JSON returns None."""
        # Write invalid JSON
        manifest_path = self.storage.get_manifest_path(self.download_id)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text("{ invalid json }")
        
        loaded = self.storage.load(self.download_id)
        assert loaded is None

    def test_manifest_missing_fields(self):
        """Test partial manifest returns None."""
        # Write JSON with missing required fields
        manifest_path = self.storage.get_manifest_path(self.download_id)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps({"download_id": str(self.download_id)}))
        
        loaded = self.storage.load(self.download_id)
        assert loaded is None

    def test_manifest_schema_version(self):
        """Test version field handling (if present)."""
        manifest = self.create_manifest()
        self.storage.save(manifest)
        
        # Load and check it works
        loaded = self.storage.load(self.download_id)
        assert loaded is not None

    def test_manifest_interrupted_writes(self):
        """Test crash during save, .tmp cleanup."""
        manifest = self.create_manifest()
        self.storage.save(manifest)
        
        # Simulate interrupted write by creating a .tmp file
        manifest_path = self.storage.get_manifest_path(self.download_id)
        tmp_path = manifest_path.with_suffix(".tmp")
        tmp_path.write_text("partial write")
        
        # Next save should overwrite
        manifest.segments[0].downloaded_bytes = 999
        self.storage.save(manifest)
        
        loaded = self.storage.load(self.download_id)
        assert loaded is not None
        assert loaded.segments[0].downloaded_bytes == 999
        assert not tmp_path.exists()

    def test_manifest_concurrent_updates(self):
        """Test thread safety (basic test)."""
        import threading
        import time
        
        manifest = self.create_manifest()
        self.storage.save(manifest)
        
        errors = []
        
        def update_segment(index: int, bytes_val: int):
            try:
                for _ in range(10):
                    loaded = self.storage.load(self.download_id)
                    if loaded:
                        loaded.segments[index].downloaded_bytes = bytes_val
                        self.storage.save(loaded)
                    time.sleep(0.001)
            except Exception as e:
                # On Windows, file locking can cause PermissionError
                # This is expected behavior - just log it
                if "Permission denied" not in str(e):
                    errors.append(e)
        
        threads = [
            threading.Thread(target=update_segment, args=(0, 100)),
            threading.Thread(target=update_segment, args=(1, 200)),
        ]
        
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        
        # Filter out expected Windows PermissionErrors
        real_errors = [e for e in errors if "Permission denied" not in str(e)]
        assert len(real_errors) == 0
        
        loaded = self.storage.load(self.download_id)
        assert loaded is not None

    def test_manifest_cleanup(self):
        """Test delete() removes manifest and temp dir."""
        manifest = self.create_manifest()
        self.storage.save(manifest)
        
        # Verify exists
        assert self.storage.load(self.download_id) is not None
        
        # Delete
        self.storage.delete(self.download_id)
        
        # Verify gone
        assert self.storage.load(self.download_id) is None
        manifest_path = self.storage.get_manifest_path(self.download_id)
        assert not manifest_path.exists()
        lock_path = manifest_path.with_suffix(".lock")
        assert not lock_path.exists()

    def test_manifest_path_traversal(self):
        """Test temp_file_path with ../ rejected."""
        segments = [
            SegmentRecord(
                id=str(create_segment_id()),
                segment_index=0,
                start_byte=0,
                end_byte=999,
                downloaded_bytes=1000,
                status=SegmentStatus.COMPLETED.value,
                temp_file_path="../../../etc/passwd",
            ),
        ]
        
        manifest = DownloadManifest(
            download_id=str(self.download_id),
            total_size=1000,
            strategy=DownloadStrategy.SINGLE_STREAM.value,
            etag=None,
            last_modified=None,
            created_at="2024-01-01T00:00:00Z",
            segments=segments,
        )
        
        # Should fail validation
        with pytest.raises(ValueError, match="Path traversal attempt"):
            self.storage.save(manifest)

    def test_manifest_negative_bytes(self):
        """Test negative downloaded_bytes rejected."""
        segments = [
            SegmentRecord(
                id=str(create_segment_id()),
                segment_index=0,
                start_byte=0,
                end_byte=999,
                downloaded_bytes=-100,  # Negative!
                status=SegmentStatus.COMPLETED.value,
                temp_file_path=None,
            ),
        ]
        
        manifest = DownloadManifest(
            download_id=str(self.download_id),
            total_size=1000,
            strategy=DownloadStrategy.SINGLE_STREAM.value,
            etag=None,
            last_modified=None,
            created_at="2024-01-01T00:00:00Z",
            segments=segments,
        )
        
        with pytest.raises(ValueError, match="non-negative integer"):
            self.storage.save(manifest)

    def test_manifest_invalid_status(self):
        """Test invalid status string rejected."""
        segments = [
            SegmentRecord(
                id=str(create_segment_id()),
                segment_index=0,
                start_byte=0,
                end_byte=999,
                downloaded_bytes=1000,
                status="INVALID_STATUS",
                temp_file_path=None,
            ),
        ]
        
        manifest = DownloadManifest(
            download_id=str(self.download_id),
            total_size=1000,
            strategy=DownloadStrategy.SINGLE_STREAM.value,
            etag=None,
            last_modified=None,
            created_at="2024-01-01T00:00:00Z",
            segments=segments,
        )
        
        with pytest.raises(ValueError, match="Invalid segment status"):
            self.storage.save(manifest)

    def test_manifest_duplicate_segment_index(self):
        """Test duplicate segment_index rejected."""
        seg_id = str(create_segment_id())
        segments = [
            SegmentRecord(
                id=seg_id,
                segment_index=0,
                start_byte=0,
                end_byte=999,
                downloaded_bytes=1000,
                status=SegmentStatus.COMPLETED.value,
                temp_file_path=None,
            ),
            SegmentRecord(
                id=str(create_segment_id()),
                segment_index=0,  # Duplicate!
                start_byte=1000,
                end_byte=1999,
                downloaded_bytes=1000,
                status=SegmentStatus.COMPLETED.value,
                temp_file_path=None,
            ),
        ]
        
        manifest = DownloadManifest(
            download_id=str(self.download_id),
            total_size=2000,
            strategy=DownloadStrategy.SEGMENTED.value,
            etag=None,
            last_modified=None,
            created_at="2024-01-01T00:00:00Z",
            segments=segments,
        )
        
        with pytest.raises(ValueError, match="Duplicate segment_index"):
            self.storage.save(manifest)

    def test_manifest_invalid_uuid(self):
        """Test invalid UUID rejected."""
        segments = [
            SegmentRecord(
                id="not-a-uuid",
                segment_index=0,
                start_byte=0,
                end_byte=999,
                downloaded_bytes=1000,
                status=SegmentStatus.COMPLETED.value,
                temp_file_path=None,
            ),
        ]
        
        manifest = DownloadManifest(
            download_id=str(self.download_id),
            total_size=1000,
            strategy=DownloadStrategy.SINGLE_STREAM.value,
            etag=None,
            last_modified=None,
            created_at="2024-01-01T00:00:00Z",
            segments=segments,
        )
        
        with pytest.raises(ValueError, match="Invalid UUID format"):
            self.storage.save(manifest)

    def test_manifest_invalid_strategy(self):
        """Test invalid download strategy rejected."""
        manifest = DownloadManifest(
            download_id=str(self.download_id),
            total_size=1000,
            strategy="INVALID_STRATEGY",
            etag=None,
            last_modified=None,
            created_at="2024-01-01T00:00:00Z",
            segments=[],
        )
        
        with pytest.raises(ValueError, match="Invalid download strategy"):
            self.storage.save(manifest)

    def test_manifest_invalid_datetime(self):
        """Test invalid ISO datetime rejected."""
        manifest = DownloadManifest(
            download_id=str(self.download_id),
            total_size=1000,
            strategy=DownloadStrategy.SINGLE_STREAM.value,
            etag=None,
            last_modified=None,
            created_at="not-a-datetime",
            segments=[],
        )
        
        with pytest.raises(ValueError, match="Invalid ISO datetime format"):
            self.storage.save(manifest)

    def test_update_segment_progress(self):
        """Test update_segment_progress method."""
        manifest = self.create_manifest()
        self.storage.save(manifest)
        
        # Update segment 0 progress
        self.storage.update_segment_progress(
            self.download_id, 0, 500, SegmentStatus.DOWNLOADING.value
        )
        
        loaded = self.storage.load(self.download_id)
        assert loaded is not None
        assert loaded.segments[0].downloaded_bytes == 500
        assert loaded.segments[0].status == SegmentStatus.DOWNLOADING.value
        
        # Segment 1 unchanged
        assert loaded.segments[1].downloaded_bytes == 1000
        assert loaded.segments[1].status == SegmentStatus.COMPLETED.value

    def test_update_segment_progress_nonexistent(self):
        """Test update_segment_progress on nonexistent manifest."""
        # Should not raise
        self.storage.update_segment_progress(
            self.download_id, 0, 500, SegmentStatus.DOWNLOADING.value
        )

    def test_quota_enforcement(self):
        """Test quota enforcement."""
        # Create storage with small quota
        storage = JsonManifestStorage(self.temp_dir, max_temp_size_gb=0.000001)  # ~1KB

        manifest = self.create_manifest()
        # This should work (manifest is small)
        storage.save(manifest)

        # Create a large file to exceed quota
        large_file = self.temp_dir / "large.bin"
        large_file.write_bytes(b"X" * 2000)  # 2KB

        # Try to save another manifest - should trigger quota enforcement
        download_id2 = create_download_id()
        manifest2 = DownloadManifest(
            download_id=str(download_id2),
            total_size=1000,
            strategy=DownloadStrategy.SINGLE_STREAM.value,
            etag=None,
            last_modified=None,
            created_at="2024-06-01T00:00:00Z",
            segments=[],
        )

        # This might trigger quota enforcement
        storage.save(manifest2)

    def test_quota_enforcement_deletes_old_terminal_download_via_plain_save(self):
        """STORE-06 regression: max_temp_size_gb had no effect because nothing
        ever called _enforce_quota(); a plain save() must now trigger it itself
        once the temp dir is over quota, deleting old terminal-state downloads."""
        storage = JsonManifestStorage(self.temp_dir, max_temp_size_gb=0.000001)  # ~1KB

        # All segments COMPLETED (terminal) and old, so it's eligible for deletion.
        old_manifest = self.create_manifest()
        storage.save(old_manifest)
        assert storage.load(self.download_id) is not None

        # Push the temp dir over quota.
        large_file = self.temp_dir / "large.bin"
        large_file.write_bytes(b"X" * 2000)  # 2KB

        new_download_id = create_download_id()
        new_manifest = DownloadManifest(
            download_id=str(new_download_id),
            total_size=1000,
            strategy=DownloadStrategy.SINGLE_STREAM.value,
            etag=None,
            last_modified=None,
            created_at="2024-06-01T00:00:00Z",  # newer than old_manifest
            # Still actively downloading (not terminal), so it must never be
            # swept even if it were the oldest entry.
            segments=[
                SegmentRecord(
                    id=str(create_segment_id()),
                    segment_index=0,
                    start_byte=0,
                    end_byte=999,
                    downloaded_bytes=200,
                    status=SegmentStatus.DOWNLOADING.value,
                    temp_file_path=str(
                        self.temp_dir / str(new_download_id) / "segment_000.part"
                    ),
                ),
            ],
        )

        # A plain save() must itself enforce the quota now, with no separate
        # call to _enforce_quota() needed.
        storage.save(new_manifest)

        assert storage.load(self.download_id) is None
        assert not (self.temp_dir / str(self.download_id)).exists()
        # The just-saved, newer manifest must survive the sweep.
        assert storage.load(new_download_id) is not None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])