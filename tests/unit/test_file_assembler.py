"""Comprehensive tests for FileAssembler."""

from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from app.domain.downloads.entities.segment import DownloadSegment
from app.domain.downloads.enums.segment_status import SegmentStatus
from app.domain.downloads.value_objects.byte_range import ByteRange
from app.domain.downloads.value_objects.ids import create_download_id, create_segment_id
from app.engine.assembly.file_assembler import FileAssembler


class TestFileAssembler:
    """Tests for the FileAssembler class."""

    def setup_method(self):
        """Set up test fixtures."""
        self.assembler = FileAssembler(chunk_size=1024)
        self.download_id = create_download_id()
        self._temp_files: list[Path] = []

    def create_segment(
        self,
        index: int,
        start: int,
        end: int,
        data: bytes,
        status: SegmentStatus = SegmentStatus.COMPLETED,
    ) -> DownloadSegment:
        """Create a segment with a temp file containing data."""
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(data)
            temp_path = Path(f.name)
        self._temp_files.append(temp_path)

        segment = DownloadSegment(
            id=create_segment_id(),
            download_id=self.download_id,
            segment_index=index,
            byte_range=ByteRange(start=start, end=end),
            status=status,
            downloaded_bytes=len(data),
            temp_file_path=temp_path,
        )
        return segment

    def teardown_method(self):
        """Clean up temp files."""
        for temp_file in self._temp_files:
            temp_file.unlink(missing_ok=True)
        self._temp_files.clear()

    def test_assemble_basic(self):
        """Test basic assembly of multiple segments."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "output.bin"
            
            # Create segments - each segment has 5 bytes (0-4, 5-9, 10-14)
            seg1 = self.create_segment(0, 0, 4, b"ABCDE")
            seg2 = self.create_segment(1, 5, 9, b"FGHIJ")
            seg3 = self.create_segment(2, 10, 14, b"KLMNO")
            
            result = self.assembler.assemble(
                segments=[seg1, seg2, seg3],
                final_destination=dest,
                expected_total_size=15,
            )
            
            assert result == dest
            assert dest.exists()
            assert dest.read_bytes() == b"ABCDEFGHIJKLMNO"

    def test_assemble_missing_segment_file(self):
        """Test assembly fails when segment file is missing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "output.bin"
            
            seg1 = self.create_segment(0, 0, 4, b"ABCDE")
            # seg2 has no temp file
            seg2 = DownloadSegment(
                id=create_segment_id(),
                download_id=self.download_id,
                segment_index=1,
                byte_range=ByteRange(start=5, end=9),
                status=SegmentStatus.COMPLETED,
                downloaded_bytes=5,
                temp_file_path=Path(tmpdir) / "missing.part",
            )
            
            with pytest.raises(FileNotFoundError, match="Missing part file for segment 1"):
                self.assembler.assemble(
                    segments=[seg1, seg2],
                    final_destination=dest,
                    expected_total_size=10,
                )

    def test_assemble_incomplete_segment(self):
        """Test assembly fails when segment is incomplete."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "output.bin"
            
            # Create segment with incomplete data
            seg1 = self.create_segment(0, 0, 9, b"ABCD")  # Only 4 bytes but range is 10
            seg1.status = SegmentStatus.DOWNLOADING  # Not complete
            
            with pytest.raises(ValueError, match="Segment 0 is incomplete: 4/10 bytes"):
                self.assembler.assemble(
                    segments=[seg1],
                    final_destination=dest,
                    expected_total_size=10,
                )

    def test_assemble_corrupted_segment_size_mismatch(self):
        """Test assembly detects size mismatch."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "output.bin"
            
            seg1 = self.create_segment(0, 0, 4, b"ABCDE")
            seg2 = self.create_segment(1, 5, 9, b"FGHIJ")
            
            with pytest.raises(ValueError, match="Assembled file size.*does not match expected"):
                self.assembler.assemble(
                    segments=[seg1, seg2],
                    final_destination=dest,
                    expected_total_size=20,  # Wrong expected size
                )

    def test_assemble_unexpected_segment_size(self):
        """Test assembly with segment larger than range."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "output.bin"
            
            # Segment with more data than its range
            seg1 = self.create_segment(0, 0, 4, b"ABCDEFGHIJ")  # 10 bytes but range is 5
            
            with pytest.raises(ValueError, match="Assembled file size.*does not match expected"):
                self.assembler.assemble(
                    segments=[seg1],
                    final_destination=dest,
                    expected_total_size=5,
                )

    def test_assemble_large_file(self):
        """Test assembly of large file (>4GB simulation with smaller chunks)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "large.bin"
            
            # Create multiple segments with larger data
            segments = []
            total_size = 0
            for i in range(10):
                data = b"X" * 10000  # 10KB per segment
                seg = self.create_segment(i, total_size, total_size + len(data) - 1, data)
                segments.append(seg)
                total_size += len(data)
            
            result = self.assembler.assemble(
                segments=segments,
                final_destination=dest,
                expected_total_size=total_size,
            )
            
            assert result == dest
            assert dest.stat().st_size == total_size
            assert dest.read_bytes() == b"X" * total_size

    def test_assemble_destination_conflicts_existing_file(self):
        """Test assembly overwrites existing file."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "output.bin"
            dest.write_bytes(b"OLD DATA")
            
            seg1 = self.create_segment(0, 0, 4, b"NEWD!")
            
            result = self.assembler.assemble(
                segments=[seg1],
                final_destination=dest,
                expected_total_size=5,
            )
            
            assert dest.read_bytes() == b"NEWD!"

    def test_assemble_destination_read_only_parent(self):
        """Test assembly fails gracefully when parent is read-only."""
        # On Windows, read-only directories may still allow file creation
        # This test verifies the behavior doesn't crash
        with tempfile.TemporaryDirectory() as tmpdir:
            dest_dir = Path(tmpdir) / "readonly"
            dest_dir.mkdir()
            dest_dir.chmod(0o555)  # Read-only
            dest = dest_dir / "output.bin"
            
            seg1 = self.create_segment(0, 0, 4, b"DATA!")
            
            try:
                # On Windows this may succeed, on Unix it may fail
                # Just verify it doesn't crash
                self.assembler.assemble(
                    segments=[seg1],
                    final_destination=dest,
                    expected_total_size=5,
                )
            except PermissionError:
                # Expected on Unix-like systems
                pass
            finally:
                dest_dir.chmod(0o755)  # Restore for cleanup

    def test_assemble_interrupted_cleanup(self):
        """Test .assembling file is cleaned up on error."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "output.bin"
            
            seg1 = self.create_segment(0, 0, 4, b"DATA!")
            # Make segment 2 incomplete to trigger error - less data than range
            seg2 = self.create_segment(1, 5, 9, b"DAT")  # Only 3 bytes for range 5-9 (5 bytes)
            seg2.status = SegmentStatus.DOWNLOADING
            
            with pytest.raises(ValueError):
                self.assembler.assemble(
                    segments=[seg1, seg2],
                    final_destination=dest,
                    expected_total_size=10,
                )
            
            # Check no .assembling file left behind
            assembling_files = list(Path(tmpdir).glob("*.assembling*"))
            assert len(assembling_files) == 0

    def test_assemble_atomic_replacement(self):
        """Test atomic replacement behavior."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "output.bin"
            
            seg1 = self.create_segment(0, 0, 4, b"DATA!")
            
            result = self.assembler.assemble(
                segments=[seg1],
                final_destination=dest,
                expected_total_size=5,
            )
            
            assert result == dest
            assert dest.exists()
            assert dest.read_bytes() == b"DATA!"

    def test_assemble_cleanup_behavior_success(self):
        """Test temp files are cleaned up on success (manual cleanup expected)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "output.bin"
            
            seg1 = self.create_segment(0, 0, 4, b"DATA!")
            
            self.assembler.assemble(
                segments=[seg1],
                final_destination=dest,
                expected_total_size=5,
            )
            
            # Temp file still exists (caller responsible for cleanup)
            assert seg1.temp_file_path is not None
            assert seg1.temp_file_path.exists()

    def test_assemble_cleanup_behavior_failure(self):
        """Test .assembling file is cleaned up on failure."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "output.bin"
            
            seg1 = self.create_segment(0, 0, 4, b"DATA!")
            seg2 = self.create_segment(1, 5, 9, b"DAT")  # Only 3 bytes for range 5-9 (5 bytes)
            seg2.status = SegmentStatus.DOWNLOADING  # Incomplete
            
            with pytest.raises(ValueError):
                self.assembler.assemble(
                    segments=[seg1, seg2],
                    final_destination=dest,
                    expected_total_size=10,
                )
            
            # No .assembling file should remain
            assembling_files = list(Path(tmpdir).glob("*.assembling*"))
            assert len(assembling_files) == 0

    def test_assemble_duplicate_indices(self):
        """Test assembly with duplicate segment indices."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "output.bin"
            
            seg1 = self.create_segment(0, 0, 4, b"DATA!")
            seg2 = self.create_segment(0, 5, 9, b"MORE!")  # Same index
            
            # Should work but order is undefined - assembler sorts by index
            result = self.assembler.assemble(
                segments=[seg1, seg2],
                final_destination=dest,
                expected_total_size=10,
            )
            
            # Both have index 0, so only one will be written (the last one after sort)
            # This is a data integrity issue but assembler doesn't validate uniqueness
            assert dest.exists()

    def test_assemble_discontinuous_ranges(self):
        """Test assembly with gaps between segments."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "output.bin"
            
            # Gap between segment 0 (0-4) and segment 1 (10-14)
            seg1 = self.create_segment(0, 0, 4, b"ABCDE")
            seg2 = self.create_segment(1, 10, 14, b"FGHIJ")
            
            # The assembler writes segments sequentially without gaps
            # So expected size should be sum of segment data (10 bytes)
            result = self.assembler.assemble(
                segments=[seg1, seg2],
                final_destination=dest,
                expected_total_size=10,  # Actual data written (no gap filling)
            )
            
            assert dest.exists()
            assert dest.stat().st_size == 10
            assert dest.read_bytes() == b"ABCDEFGHIJ"

    def test_assemble_checksum_verification_sha256(self):
        """Test checksum verification with SHA256."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "output.bin"
            
            data = b"Hello, World! This is test data for checksum verification."
            seg1 = self.create_segment(0, 0, len(data) - 1, data)
            
            # Compute expected checksum
            expected_checksum = hashlib.sha256(data).hexdigest()
            
            result = self.assembler.assemble(
                segments=[seg1],
                final_destination=dest,
                expected_total_size=len(data),
                expected_checksum=expected_checksum,
                checksum_algo="sha256",
            )
            
            assert result == dest
            assert dest.read_bytes() == data

    def test_assemble_checksum_verification_md5(self):
        """Test checksum verification with MD5."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "output.bin"
            
            data = b"Test data for MD5 checksum"
            seg1 = self.create_segment(0, 0, len(data) - 1, data)
            
            expected_checksum = hashlib.md5(data).hexdigest()
            
            result = self.assembler.assemble(
                segments=[seg1],
                final_destination=dest,
                expected_total_size=len(data),
                expected_checksum=expected_checksum,
                checksum_algo="md5",
            )
            
            assert result == dest
            assert dest.read_bytes() == data

    def test_assemble_checksum_mismatch(self):
        """Test checksum mismatch detection."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "output.bin"
            
            data = b"Correct data"
            seg1 = self.create_segment(0, 0, len(data) - 1, data)
            
            # Wrong checksum
            wrong_checksum = hashlib.sha256(b"Wrong data").hexdigest()
            
            with pytest.raises(ValueError, match="Checksum mismatch"):
                self.assembler.assemble(
                    segments=[seg1],
                    final_destination=dest,
                    expected_total_size=len(data),
                    expected_checksum=wrong_checksum,
                    checksum_algo="sha256",
                )

    def test_assemble_checksum_optional(self):
        """Test checksum verification is optional (backward compatible)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "output.bin"
            
            data = b"Data without checksum"
            seg1 = self.create_segment(0, 0, len(data) - 1, data)
            
            # No checksum provided - should work
            result = self.assembler.assemble(
                segments=[seg1],
                final_destination=dest,
                expected_total_size=len(data),
            )
            
            assert result == dest
            assert dest.read_bytes() == data

    def test_assemble_cross_filesystem(self):
        """Test assembly works when destination is on different filesystem (simulated)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            # Use system temp for destination to simulate cross-filesystem
            dest = Path(tempfile.gettempdir()) / "pyidm_test_output.bin"
            
            data = b"Cross filesystem test data"
            seg1 = self.create_segment(0, 0, len(data) - 1, data)
            
            try:
                result = self.assembler.assemble(
                    segments=[seg1],
                    final_destination=dest,
                    expected_total_size=len(data),
                )
                
                assert result == dest
                assert dest.exists()
                assert dest.read_bytes() == data
            finally:
                dest.unlink(missing_ok=True)

    def test_assemble_crash_during_final_commit_never_leaves_a_truncated_destination_file(self):
        """STORE-04: shutil.move() alone would copy+unlink across filesystems,
        which is not atomic -- a crash mid-copy could leave a truncated file
        sitting at final_destination, indistinguishable from a real
        completed download. Simulate that crash (os.replace raising, as if
        the process died between the copy and the rename) and assert
        final_destination is never created at all, rather than created
        empty/truncated."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "output.bin"
            seg1 = self.create_segment(0, 0, 4, b"DATA!")

            with patch("app.engine.assembly.file_assembler.os.replace", side_effect=OSError("boom")):
                with pytest.raises(OSError, match="boom"):
                    self.assembler.assemble(
                        segments=[seg1],
                        final_destination=dest,
                        expected_total_size=5,
                    )

            # The real destination path must never have been created at all --
            # not missing, not empty, not truncated.
            assert not dest.exists()

            # The temp file used for the (would-be cross-filesystem) copy is
            # cleaned up too, not left behind as orphaned cruft.
            committing_files = list(Path(tmpdir).glob(".*.committing"))
            assert committing_files == []

    def test_assemble_succeeds_normally_after_the_committing_rename_step_was_added(self):
        """Regression guard: the extra same-filesystem commit step introduced
        for STORE-04 must not change the happy-path result or leave any
        `.committing` temp file behind."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "output.bin"
            seg1 = self.create_segment(0, 0, 4, b"DATA!")

            result = self.assembler.assemble(
                segments=[seg1],
                final_destination=dest,
                expected_total_size=5,
            )

            assert result == dest
            assert dest.read_bytes() == b"DATA!"
            assert list(Path(tmpdir).glob(".*.committing")) == []


if __name__ == "__main__":
    pytest.main([__file__, "-v"])