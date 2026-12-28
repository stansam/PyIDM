"""Cross-platform advisory file locking, shared by every JSON-manifest storage class.

Uses a separate `.lock` file alongside the real one, so locking never
interferes with reading/writing the manifest itself. On Windows, uses
`msvcrt.locking`; on POSIX, `fcntl.flock`.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import IO


def acquire_lock(path: Path, exclusive: bool = False) -> IO[str]:
    """Acquire an advisory lock for `path`, returning the open lock-file handle."""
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


def release_lock(lock_file: IO[str]) -> None:
    """Release a lock previously acquired with `acquire_lock`."""
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    finally:
        lock_file.close()
