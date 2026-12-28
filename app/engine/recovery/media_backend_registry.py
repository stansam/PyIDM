"""Breadcrumb registry letting orphan recovery find HLS/DASH/Mux/YouTube temp dirs.

Unlike the standard engine's own segment temp files (always under one
central `settings.temp_dir`), the specialized media backends keep their
temp dirs beside each download's own destination directory
(`download.final_path.parent / ".pyidm_hls_temp"` etc.) -- so there is no
single root `scan_orphaned_temp_dirs()` can walk to find them, the way it
does for the standard engine's temp dirs. `DownloadOrchestrator` records a
pointer here, under the same central temp dir, before handing a download
to a specialized backend, so a later scan can still find it even if the
download's DB row is lost entirely.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from app.domain.downloads.value_objects.ids import DownloadId
from app.infrastructure.filesystem.file_lock import acquire_lock, release_lock

logger = logging.getLogger(__name__)

_REGISTRY_NAME = "media_backend_temp_dirs.json"


def _registry_path(temp_base_dir: Path) -> Path:
    return temp_base_dir / _REGISTRY_NAME


def _load_locked(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return dict(data) if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning(f"Failed to load media-backend temp dir registry: {e}")
        return {}


def _save_locked(path: Path, entries: dict[str, str]) -> None:
    tmp_path = path.with_suffix(".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(entries, f, indent=2)
    tmp_path.replace(path)


def register(temp_base_dir: Path, download_id: DownloadId, destination_dir: Path) -> None:
    """Record that `download_id`'s specialized backend keeps its temp dir
    somewhere under `destination_dir`."""
    path = _registry_path(temp_base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = None
    try:
        lock_file = acquire_lock(path, exclusive=True)
        entries = _load_locked(path)
        entries[str(download_id)] = str(destination_dir)
        _save_locked(path, entries)
    finally:
        if lock_file:
            release_lock(lock_file)


def unregister(temp_base_dir: Path, download_id: DownloadId) -> None:
    """Remove a download's breadcrumb once its backend finishes normally."""
    path = _registry_path(temp_base_dir)
    if not path.exists():
        return
    lock_file = None
    try:
        lock_file = acquire_lock(path, exclusive=True)
        entries = _load_locked(path)
        entries.pop(str(download_id), None)
        _save_locked(path, entries)
    finally:
        if lock_file:
            release_lock(lock_file)


def load_all(temp_base_dir: Path) -> dict[str, Path]:
    """Read every recorded breadcrumb: download_id string -> destination directory."""
    path = _registry_path(temp_base_dir)
    if not path.exists():
        return {}
    lock_file = None
    try:
        lock_file = acquire_lock(path, exclusive=False)
        entries = _load_locked(path)
    finally:
        if lock_file:
            release_lock(lock_file)
    return {k: Path(v) for k, v in entries.items()}
