"""JSON-backed manifest tracking an HLS/DASH media-segment download's progress.

Deliberately separate from `app.infrastructure.filesystem.manifest_storage`'s
`DownloadManifest`/`SegmentRecord`, which model byte-range slices of one big
progressive file — a different concept from a stream made of many small,
individually-addressed segments. Reuses the same cross-platform advisory
locking as that module (`file_lock.py`) for crash-safe writes.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from app.domain.downloads.value_objects.ids import DownloadId, parse_download_id
from app.engine.media.segment_ref import MediaSegmentRef
from app.infrastructure.filesystem.file_lock import acquire_lock, release_lock

logger = logging.getLogger(__name__)

_MANIFEST_NAME = "media_segments.json"


@dataclass
class MediaSegmentManifest:
    """Tracks which segments of an HLS/DASH stream have been fetched to disk."""

    download_id: str
    playlist_url: str
    segments: list[MediaSegmentRef] = field(default_factory=list)
    completed_indices: set[int] = field(default_factory=set)
    is_live: bool = False
    cumulative_duration_sec: float = 0.0

    @property
    def is_complete(self) -> bool:
        return bool(self.segments) and all(
            s.index in self.completed_indices for s in self.segments
        )

    def pending_segments(self) -> list[MediaSegmentRef]:
        """Segments not yet fetched, in order."""
        return [s for s in self.segments if s.index not in self.completed_indices]


class MediaSegmentManifestStorage:
    """Manages `<temp_dir>/<download_id>/media_segments.json` and segment part files."""

    def __init__(self, temp_base_dir: Path) -> None:
        self._temp_base_dir = temp_base_dir

    def get_download_dir(self, download_id: DownloadId) -> Path:
        return self._temp_base_dir / str(download_id)

    def get_manifest_path(self, download_id: DownloadId) -> Path:
        return self.get_download_dir(download_id) / _MANIFEST_NAME

    def segment_path(self, download_id: DownloadId, index: int) -> Path:
        return self.get_download_dir(download_id) / f"seg_{index}.part"

    def save(self, manifest: MediaSegmentManifest) -> None:
        path = self.get_manifest_path(parse_download_id(manifest.download_id))
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(".tmp")

        data = {
            "download_id": manifest.download_id,
            "playlist_url": manifest.playlist_url,
            "segments": [
                {
                    "index": s.index,
                    "url": s.url,
                    "duration_sec": s.duration_sec,
                    "byte_range": list(s.byte_range) if s.byte_range else None,
                    "is_init_segment": s.is_init_segment,
                }
                for s in manifest.segments
            ],
            "completed_indices": sorted(manifest.completed_indices),
            "is_live": manifest.is_live,
            "cumulative_duration_sec": manifest.cumulative_duration_sec,
        }

        lock_file = None
        try:
            lock_file = acquire_lock(path, exclusive=True)
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            tmp_path.replace(path)
        finally:
            if lock_file:
                release_lock(lock_file)

    def load(self, download_id: DownloadId) -> MediaSegmentManifest | None:
        path = self.get_manifest_path(download_id)
        if not path.exists():
            return None
        lock_file = None
        try:
            lock_file = acquire_lock(path, exclusive=False)
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            segments = [
                MediaSegmentRef(
                    index=s["index"],
                    url=s["url"],
                    duration_sec=s.get("duration_sec"),
                    byte_range=tuple(s["byte_range"]) if s.get("byte_range") else None,
                    is_init_segment=s.get("is_init_segment", False),
                )
                for s in data["segments"]
            ]
            return MediaSegmentManifest(
                download_id=data["download_id"],
                playlist_url=data["playlist_url"],
                segments=segments,
                completed_indices=set(data.get("completed_indices", [])),
                is_live=data.get("is_live", False),
                cumulative_duration_sec=data.get("cumulative_duration_sec", 0.0),
            )
        except Exception as e:
            logger.warning(f"Failed to load media-segment manifest for {download_id}: {e}")
            return None
        finally:
            if lock_file:
                release_lock(lock_file)

    def mark_complete(
        self, manifest: MediaSegmentManifest, index: int, segment_duration_sec: float | None
    ) -> None:
        """Mark one segment fetched and persist, so a crash/pause loses at most one segment."""
        manifest.completed_indices.add(index)
        if segment_duration_sec:
            manifest.cumulative_duration_sec += segment_duration_sec
        self.save(manifest)

    def cleanup(self, download_id: DownloadId) -> None:
        """Remove the manifest and all segment part files once assembly succeeds."""
        import shutil

        shutil.rmtree(self.get_download_dir(download_id), ignore_errors=True)
