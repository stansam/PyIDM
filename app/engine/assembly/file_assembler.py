"""Atomic file assembly stitching segment chunks into the verified destination file."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from pathlib import Path

from app.domain.downloads.entities.segment import DownloadSegment
from app.shared.constants import ASSEMBLING_SUFFIX, DEFAULT_CHUNK_SIZE_BYTES


class FileAssembler:
    """Assembles segmented part files in sequential order with atomic replacement."""

    def __init__(self, chunk_size: int = DEFAULT_CHUNK_SIZE_BYTES) -> None:
        self._chunk_size = chunk_size

    def assemble(
        self,
        segments: list[DownloadSegment],
        final_destination: Path,
        expected_total_size: int,
        expected_checksum: str | None = None,
        checksum_algo: str = "sha256",
    ) -> Path:
        """Stream chunks from sorted segment files into a temp file, then atomically rename.
        
        Args:
            segments: List of segments to assemble
            final_destination: Final destination path
            expected_total_size: Expected total file size for verification
            expected_checksum: Optional expected checksum (SHA256, MD5, or ETag)
            checksum_algo: Checksum algorithm to use (sha256, md5)
        """
        final_destination.parent.mkdir(parents=True, exist_ok=True)
        
        # Create temp file in system temp dir for cross-filesystem support
        with tempfile.NamedTemporaryFile(
            dir=tempfile.gettempdir(),
            prefix=f".{final_destination.name}.assembling.",
            delete=False
        ) as tmp:
            assembling_path = Path(tmp.name)

        sorted_segments = sorted(segments, key=lambda s: s.segment_index)

        # Validate all segments are complete before starting assembly
        for seg in sorted_segments:
            if not seg.is_complete:
                raise ValueError(
                    f"Segment {seg.segment_index} is incomplete: "
                    f"{seg.downloaded_bytes}/{seg.byte_range.length} bytes"
                )

        try:
            with open(assembling_path, "wb") as outfile:
                for seg in sorted_segments:
                    if not seg.temp_file_path or not seg.temp_file_path.exists():
                        raise FileNotFoundError(
                            f"Missing part file for segment {seg.segment_index}: {seg.temp_file_path}"
                        )

                    with open(seg.temp_file_path, "rb") as infile:
                        while True:
                            chunk = infile.read(self._chunk_size)
                            if not chunk:
                                break
                            outfile.write(chunk)
                
                # Force data to disk
                outfile.flush()
                os.fsync(outfile.fileno())

            # Verification
            actual_size = assembling_path.stat().st_size
            if expected_total_size > 0 and actual_size != expected_total_size:
                raise ValueError(
                    f"Assembled file size ({actual_size}) does not match expected ({expected_total_size})"
                )

            # Checksum verification if provided
            if expected_checksum:
                actual_checksum = self._compute_checksum(assembling_path, checksum_algo)
                if actual_checksum.lower() != expected_checksum.lower():
                    raise ValueError(
                        f"Checksum mismatch: expected {expected_checksum}, got {actual_checksum}"
                    )

            # STORE-04: shutil.move() alone falls back to copy+unlink when
            # assembling_path (OS temp dir) and final_destination are on
            # different filesystems -- that copy is NOT atomic, so a crash
            # mid-copy would leave a truncated file sitting at the real
            # destination path, indistinguishable from a genuinely completed
            # download. Landing the (unavoidable, possibly cross-filesystem)
            # copy at a temp name first, then only ever touching the real
            # destination path via a same-filesystem os.replace(), means
            # final_destination is always either absent or fully correct.
            committing_path = final_destination.with_name(f".{final_destination.name}.committing")
            try:
                shutil.move(str(assembling_path), str(committing_path))
                os.replace(committing_path, final_destination)
            except Exception:
                committing_path.unlink(missing_ok=True)
                raise
            return final_destination

        except Exception:
            if assembling_path.exists():
                assembling_path.unlink(missing_ok=True)
            raise

    def _compute_checksum(self, path: Path, algo: str) -> str:
        """Compute checksum of a file."""
        h = hashlib.new(algo)
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                h.update(chunk)
        return h.hexdigest()
