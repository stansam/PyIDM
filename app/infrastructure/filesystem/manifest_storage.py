"""JSON-backed manifest storage for segmented downloads."""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import IO

from app.domain.downloads.enums.segment_status import SegmentStatus
from app.domain.downloads.enums.strategy import DownloadStrategy
from app.domain.downloads.value_objects.ids import DownloadId
from app.shared.constants import DEFAULT_MANIFEST_NAME


logger = logging.getLogger(__name__)


@dataclass
class SegmentRecord:
    id: str
    segment_index: int
    start_byte: int
    end_byte: int
    downloaded_bytes: int
    status: str
    temp_file_path: str | None


@dataclass
class DownloadManifest:
    download_id: str
    total_size: int
    strategy: str
    etag: str | None
    last_modified: str | None
    created_at: str
    # S32A: Rich metadata for HLS/DASH/live streams
    media_type: str | None = None
    variant: dict[str, object] | None = None
    companion_audio_url: str | None = None
    is_live: bool = False
    codecs: str | None = None
    segments: list[SegmentRecord] = field(default_factory=list)


def _validate_uuid(value: str, field_name: str) -> None:
    """Validate that a string is a valid UUID."""
    try:
        uuid.UUID(value)
    except ValueError as e:
        raise ValueError(f"Invalid UUID format for {field_name}: {value}") from e


def _validate_non_negative_int(value: int, field_name: str) -> None:
    """Validate that an integer is non-negative."""
    if not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer, got: {value}")


def _validate_segment_status(value: str) -> None:
    """Validate that a string is a valid SegmentStatus."""
    try:
        SegmentStatus(value)
    except ValueError as e:
        raise ValueError(
            f"Invalid segment status: {value}. Valid values: {[s.value for s in SegmentStatus]}"
        ) from e


def _validate_download_strategy(value: str) -> None:
    """Validate that a string is a valid DownloadStrategy."""
    try:
        DownloadStrategy(value)
    except ValueError as e:
        raise ValueError(
            f"Invalid download strategy: {value}. "
            f"Valid values: {[s.value for s in DownloadStrategy]}"
        ) from e


def _validate_iso_datetime(value: str, field_name: str) -> None:
    """Validate that a string is a valid ISO format datetime."""
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as e:
        raise ValueError(f"Invalid ISO datetime format for {field_name}: {value}") from e


def _validate_temp_file_path(path: str | None, temp_base_dir: Path) -> None:
    """Validate that temp_file_path is within the temp base directory (no path traversal)."""
    if path is None:
        return
    try:
        resolved_path = Path(path).resolve()
        resolved_base = temp_base_dir.resolve()
        if not resolved_path.is_relative_to(resolved_base):
            raise ValueError(f"Path traversal attempt: {path} not within {temp_base_dir}")
    except Exception as e:
        raise ValueError(f"Invalid temp_file_path: {path} - {e}") from e


def _validate_segment_record(data: dict, temp_base_dir: Path) -> SegmentRecord:
    """Validate and construct a SegmentRecord from raw data."""
    # Type checks
    if not isinstance(data.get("id"), str):
        raise ValueError("SegmentRecord.id must be a string")
    if not isinstance(data.get("segment_index"), int):
        raise ValueError("SegmentRecord.segment_index must be an integer")
    if not isinstance(data.get("start_byte"), int):
        raise ValueError("SegmentRecord.start_byte must be an integer")
    if not isinstance(data.get("end_byte"), int):
        raise ValueError("SegmentRecord.end_byte must be an integer")
    if not isinstance(data.get("downloaded_bytes"), int):
        raise ValueError("SegmentRecord.downloaded_bytes must be an integer")
    if not isinstance(data.get("status"), str):
        raise ValueError("SegmentRecord.status must be a string")
    if data.get("temp_file_path") is not None and not isinstance(data.get("temp_file_path"), str):
        raise ValueError("SegmentRecord.temp_file_path must be a string or null")

    # Range checks
    _validate_uuid(data["id"], "SegmentRecord.id")
    _validate_non_negative_int(data["segment_index"], "SegmentRecord.segment_index")
    _validate_non_negative_int(data["start_byte"], "SegmentRecord.start_byte")
    _validate_non_negative_int(data["end_byte"], "SegmentRecord.end_byte")
    _validate_non_negative_int(data["downloaded_bytes"], "SegmentRecord.downloaded_bytes")

    if data["start_byte"] > data["end_byte"]:
        raise ValueError(f"start_byte ({data['start_byte']}) must be <= end_byte ({data['end_byte']})")

    segment_length = data["end_byte"] - data["start_byte"] + 1
    if data["downloaded_bytes"] > segment_length:
        raise ValueError(
            f"downloaded_bytes ({data['downloaded_bytes']}) exceeds segment length ({segment_length})"
        )

    _validate_segment_status(data["status"])
    _validate_temp_file_path(data.get("temp_file_path"), temp_base_dir)

    return SegmentRecord(
        id=data["id"],
        segment_index=data["segment_index"],
        start_byte=data["start_byte"],
        end_byte=data["end_byte"],
        downloaded_bytes=data["downloaded_bytes"],
        status=data["status"],
        temp_file_path=data.get("temp_file_path"),
    )


def _validate_manifest(data: dict, temp_base_dir: Path) -> DownloadManifest:
    """Validate and construct a DownloadManifest from raw data."""
    # Validate top-level fields
    if not isinstance(data.get("download_id"), str):
        raise ValueError("DownloadManifest.download_id must be a string")
    if not isinstance(data.get("total_size"), int):
        raise ValueError("DownloadManifest.total_size must be an integer")
    if not isinstance(data.get("strategy"), str):
        raise ValueError("DownloadManifest.strategy must be a string")
    if data.get("etag") is not None and not isinstance(data.get("etag"), str):
        raise ValueError("DownloadManifest.etag must be a string or null")
    if data.get("last_modified") is not None and not isinstance(data.get("last_modified"), str):
        raise ValueError("DownloadManifest.last_modified must be a string or null")
    if not isinstance(data.get("created_at"), str):
        raise ValueError("DownloadManifest.created_at must be a string")
    if not isinstance(data.get("segments"), list):
        raise ValueError("DownloadManifest.segments must be a list")

    _validate_uuid(data["download_id"], "DownloadManifest.download_id")
    _validate_non_negative_int(data["total_size"], "DownloadManifest.total_size")
    _validate_download_strategy(data["strategy"])
    _validate_iso_datetime(data["created_at"], "DownloadManifest.created_at")

    # Validate each segment
    segments = []
    seen_indices = set()
    for seg_data in data["segments"]:
        segment = _validate_segment_record(seg_data, temp_base_dir)
        if segment.segment_index in seen_indices:
            raise ValueError(f"Duplicate segment_index: {segment.segment_index}")
        seen_indices.add(segment.segment_index)
        segments.append(segment)

    return DownloadManifest(
        download_id=data["download_id"],
        total_size=data["total_size"],
        strategy=data["strategy"],
        etag=data.get("etag"),
        last_modified=data.get("last_modified"),
        created_at=data["created_at"],
        # S32A: Load rich metadata
        media_type=data.get("media_type"),
        variant=data.get("variant"),
        companion_audio_url=data.get("companion_audio_url"),
        is_live=data.get("is_live", False),
        codecs=data.get("codecs"),
        segments=segments,
    )


class JsonManifestStorage:
    """Manages disk manifests (.pyidm_temp/<download_id>/manifest.json) for crash recovery."""

    def __init__(self, temp_base_dir: Path, max_temp_size_gb: float = 10.0) -> None:
        self._temp_base_dir = temp_base_dir
        self._max_temp_bytes = int(max_temp_size_gb * 1024**3)

    def get_manifest_path(self, download_id: DownloadId) -> Path:
        return self._temp_base_dir / str(download_id) / DEFAULT_MANIFEST_NAME

    def _check_quota(self, additional_bytes: int = 0) -> bool:
        """Check if adding additional_bytes would exceed the quota."""
        if not self._temp_base_dir.exists():
            return True
        total = sum(
            f.stat().st_size for f in self._temp_base_dir.rglob("*") if f.is_file()
        )
        return (total + additional_bytes) <= self._max_temp_bytes

    def _enforce_quota(self) -> None:
        """Enforce quota by deleting oldest temp dirs for completed/failed downloads."""
        if not self._temp_base_dir.exists():
            return
        
        # Get all temp directories with their manifests
        temp_dirs = []
        for temp_dir in self._temp_base_dir.iterdir():
            if not temp_dir.is_dir():
                continue
            try:
                from app.domain.downloads.value_objects.ids import parse_download_id
                download_id = parse_download_id(temp_dir.name)
                manifest = self.load(download_id)
                if manifest:
                    # Parse created_at to determine age
                    created_at = datetime.fromisoformat(manifest.created_at.replace("Z", "+00:00"))
                    temp_dirs.append((created_at, temp_dir, manifest))
            except Exception:
                continue
        
        # Sort by creation time (oldest first)
        temp_dirs.sort(key=lambda x: x[0])
        
        # Delete oldest dirs until under quota
        for _, temp_dir, manifest in temp_dirs:
            if self._check_quota():
                break
            # Only delete if download is in terminal state (check if all segments are completed/failed)
            all_terminal = all(
                seg.status in ("COMPLETED", "FAILED") for seg in manifest.segments
            )
            if all_terminal:
                import shutil
                shutil.rmtree(temp_dir, ignore_errors=True)
                logger.info(f"Deleted old temp dir {temp_dir.name} to enforce quota")

    def _acquire_lock(self, path: Path, exclusive: bool = False) -> IO:
        """Acquire a file lock for the manifest.
        
        Uses a separate .lock file to avoid issues with locking the actual manifest file.
        On Windows, uses msvcrt.locking; on Unix, uses fcntl.flock.
        """
        lock_path = path.with_suffix(".lock")
        lock_path.touch(exist_ok=True)
        lock_file = open(lock_path, "r+")
        
        try:
            if os.name == "nt":
                import msvcrt
                if exclusive:
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBRLCK, 1)
            else:
                import fcntl
                if exclusive:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                else:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH)
        except Exception:
            lock_file.close()
            raise
        
        return lock_file

    def _release_lock(self, lock_file: IO) -> None:
        """Release a file lock."""
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        finally:
            lock_file.close()

    def save(self, manifest: DownloadManifest) -> None:
        path = self.get_manifest_path(DownloadId(Path(manifest.download_id).name))  # type: ignore[arg-type]
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(".tmp")

        # Validate manifest before saving
        data = asdict(manifest)
        _validate_manifest(data, self._temp_base_dir)
        
        lock_file = None
        try:
            lock_file = self._acquire_lock(path, exclusive=True)
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())  # Force to disk
            tmp_path.replace(path)
        finally:
            if lock_file:
                self._release_lock(lock_file)

        # STORE-06: max_temp_size_gb had no effect because nothing ever called
        # _enforce_quota(). Cheap check first (file-size scan only, no manifest
        # parsing) so the common in-budget case stays fast on every save().
        if not self._check_quota():
            self._enforce_quota()

    def load(self, download_id: DownloadId) -> DownloadManifest | None:
        path = self.get_manifest_path(download_id)
        if not path.exists():
            return None
        lock_file = None
        try:
            lock_file = self._acquire_lock(path, exclusive=False)
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            return _validate_manifest(data, self._temp_base_dir)
        except Exception as e:
            logger.warning(f"Failed to load manifest for {download_id}: {e}")
            return None
        finally:
            if lock_file:
                self._release_lock(lock_file)

    def update_segment_progress(
        self, download_id: DownloadId, segment_index: int, downloaded_bytes: int, status: str
    ) -> None:
        """Update a single segment's progress in the manifest."""
        path = self.get_manifest_path(download_id)
        if not path.exists():
            return
        
        lock_file = None
        try:
            lock_file = self._acquire_lock(path, exclusive=True)
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            
            # Update the segment
            for seg in data.get("segments", []):
                if seg.get("segment_index") == segment_index:
                    seg["downloaded_bytes"] = downloaded_bytes
                    seg["status"] = status
                    break
            
            # Write back atomically
            tmp_path = path.with_suffix(".tmp")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            tmp_path.replace(path)
        except Exception as e:
            logger.warning(f"Failed to update segment progress for {download_id}: {e}")
        finally:
            if lock_file:
                self._release_lock(lock_file)

    def delete(self, download_id: DownloadId) -> None:
        path = self.get_manifest_path(download_id)
        if path.exists():
            path.unlink()
        # Also remove lock file if it exists
        lock_path = path.with_suffix(".lock")
        if lock_path.exists():
            lock_path.unlink()
