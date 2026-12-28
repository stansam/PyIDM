"""JSON-backed manifest storage for segmented downloads."""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import IO, cast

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


def _validate_segment_record(data: dict[str, object], temp_base_dir: Path) -> SegmentRecord:
    """Validate and construct a SegmentRecord from raw data."""
    # Type checks, narrowing each field into a local variable so both the
    # range checks below and the final construction see a precise type
    # instead of the raw dict's `object` values.
    seg_id = data.get("id")
    if not isinstance(seg_id, str):
        raise ValueError("SegmentRecord.id must be a string")
    segment_index = data.get("segment_index")
    if not isinstance(segment_index, int):
        raise ValueError("SegmentRecord.segment_index must be an integer")
    start_byte = data.get("start_byte")
    if not isinstance(start_byte, int):
        raise ValueError("SegmentRecord.start_byte must be an integer")
    end_byte = data.get("end_byte")
    if not isinstance(end_byte, int):
        raise ValueError("SegmentRecord.end_byte must be an integer")
    downloaded_bytes = data.get("downloaded_bytes")
    if not isinstance(downloaded_bytes, int):
        raise ValueError("SegmentRecord.downloaded_bytes must be an integer")
    status = data.get("status")
    if not isinstance(status, str):
        raise ValueError("SegmentRecord.status must be a string")
    temp_file_path = data.get("temp_file_path")
    if temp_file_path is not None and not isinstance(temp_file_path, str):
        raise ValueError("SegmentRecord.temp_file_path must be a string or null")

    # Range checks
    _validate_uuid(seg_id, "SegmentRecord.id")
    _validate_non_negative_int(segment_index, "SegmentRecord.segment_index")
    _validate_non_negative_int(start_byte, "SegmentRecord.start_byte")
    _validate_non_negative_int(end_byte, "SegmentRecord.end_byte")
    _validate_non_negative_int(downloaded_bytes, "SegmentRecord.downloaded_bytes")

    if start_byte > end_byte:
        raise ValueError(f"start_byte ({start_byte}) must be <= end_byte ({end_byte})")

    segment_length = end_byte - start_byte + 1
    if downloaded_bytes > segment_length:
        raise ValueError(
            f"downloaded_bytes ({downloaded_bytes}) exceeds segment length ({segment_length})"
        )

    _validate_segment_status(status)
    _validate_temp_file_path(temp_file_path, temp_base_dir)

    return SegmentRecord(
        id=seg_id,
        segment_index=segment_index,
        start_byte=start_byte,
        end_byte=end_byte,
        downloaded_bytes=downloaded_bytes,
        status=status,
        temp_file_path=temp_file_path,
    )


def _validate_manifest(data: dict[str, object], temp_base_dir: Path) -> DownloadManifest:
    """Validate and construct a DownloadManifest from raw data."""
    # Validate top-level fields, narrowing each into a local variable so the
    # construction below sees a precise type instead of the raw dict's
    # `object` values.
    download_id = data.get("download_id")
    if not isinstance(download_id, str):
        raise ValueError("DownloadManifest.download_id must be a string")
    total_size = data.get("total_size")
    if not isinstance(total_size, int):
        raise ValueError("DownloadManifest.total_size must be an integer")
    strategy = data.get("strategy")
    if not isinstance(strategy, str):
        raise ValueError("DownloadManifest.strategy must be a string")
    etag = data.get("etag")
    if etag is not None and not isinstance(etag, str):
        raise ValueError("DownloadManifest.etag must be a string or null")
    last_modified = data.get("last_modified")
    if last_modified is not None and not isinstance(last_modified, str):
        raise ValueError("DownloadManifest.last_modified must be a string or null")
    created_at = data.get("created_at")
    if not isinstance(created_at, str):
        raise ValueError("DownloadManifest.created_at must be a string")
    raw_segments = data.get("segments")
    if not isinstance(raw_segments, list):
        raise ValueError("DownloadManifest.segments must be a list")
    # S32A: rich metadata fields
    media_type = data.get("media_type")
    if media_type is not None and not isinstance(media_type, str):
        raise ValueError("DownloadManifest.media_type must be a string or null")
    variant = data.get("variant")
    if variant is not None and not isinstance(variant, dict):
        raise ValueError("DownloadManifest.variant must be an object or null")
    companion_audio_url = data.get("companion_audio_url")
    if companion_audio_url is not None and not isinstance(companion_audio_url, str):
        raise ValueError("DownloadManifest.companion_audio_url must be a string or null")
    is_live = data.get("is_live", False)
    if not isinstance(is_live, bool):
        raise ValueError("DownloadManifest.is_live must be a boolean")
    codecs = data.get("codecs")
    if codecs is not None and not isinstance(codecs, str):
        raise ValueError("DownloadManifest.codecs must be a string or null")

    _validate_uuid(download_id, "DownloadManifest.download_id")
    _validate_non_negative_int(total_size, "DownloadManifest.total_size")
    _validate_download_strategy(strategy)
    _validate_iso_datetime(created_at, "DownloadManifest.created_at")

    # Validate each segment
    segments = []
    seen_indices = set()
    for seg_data in raw_segments:
        if not isinstance(seg_data, dict):
            raise ValueError("DownloadManifest.segments entries must be objects")
        segment = _validate_segment_record(seg_data, temp_base_dir)
        if segment.segment_index in seen_indices:
            raise ValueError(f"Duplicate segment_index: {segment.segment_index}")
        seen_indices.add(segment.segment_index)
        segments.append(segment)

    return DownloadManifest(
        download_id=download_id,
        total_size=total_size,
        strategy=strategy,
        etag=etag,
        last_modified=last_modified,
        created_at=created_at,
        # S32A: Load rich metadata
        media_type=media_type,
        variant=variant,
        companion_audio_url=companion_audio_url,
        is_live=is_live,
        codecs=codecs,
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

    def _acquire_lock(self, path: Path, exclusive: bool = False) -> IO[str]:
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

    def _release_lock(self, lock_file: IO[str]) -> None:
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
        data = cast("dict[str, object]", asdict(manifest))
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
