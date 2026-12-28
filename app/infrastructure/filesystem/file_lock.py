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

            # mypy type-checks against the Windows stdlib stubs on this
            # platform, where `fcntl`'s members are conditioned on
            # `sys.platform != "win32"` and so appear undefined here, even
            # though this branch only ever runs on POSIX at runtime.
            if exclusive:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)  # type: ignore[attr-defined]
            else:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH)  # type: ignore[attr-defined]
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

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]
    finally:
        lock_file.close()
