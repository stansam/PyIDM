"""CLI launcher for PyIDM Native Messaging Host.

ARCH-02 note: this module's `main()` is a second process's composition
root -- it constructs `Container` directly, same as `app/main.py` does for
the GUI process -- which is a legitimate, accepted exception to "infra
doesn't import the application layer." Composition roots are exempt from
that rule everywhere; this one just happens to be reached by launching a
script under `app/infrastructure/browser/` (where the native-messaging
manifest `registration.py` writes must point an OS-level browser at an
exact file path) rather than living at the top level like `app/main.py`.
Moving it there was considered and deferred: any already-registered native
host would need to be re-registered, for a purely cosmetic improvement.
`server.py`/`native_host.py` themselves (the actual infra adapters this
process builds) depend on the narrow `BrowserBridgeContext` protocol
instead of the full `Container`, which is the substantive half of ARCH-02.
"""

from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import IO

# Ensure repository root is on sys.path when invoked via host.bat or directly
_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def _configure_logging() -> logging.Logger:
    """Configure native host logging exclusively to log file and stderr (never stdout)."""
    log_dir = Path.home() / ".pyidm" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "native_host.log"

    root_logger = logging.getLogger("PyIDM")
    root_logger.setLevel(logging.INFO)
    if not root_logger.handlers:
        formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        file_handler = RotatingFileHandler(
            log_file, maxBytes=1_048_576, backupCount=3, encoding="utf-8"
        )
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)

        stderr_handler = logging.StreamHandler(sys.stderr)
        stderr_handler.setLevel(logging.WARNING)
        stderr_handler.setFormatter(formatter)
        root_logger.addHandler(stderr_handler)

    return logging.getLogger("PyIDM.HostCLI")


def _prepare_stdio_streams() -> tuple[IO[bytes], IO[bytes]]:
    """Capture binary stdin/stdout and redirect sys.stdout to sys.stderr to prevent framing corruption."""
    if sys.platform == "win32":
        import msvcrt

        try:
            msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
            msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
        except Exception:
            pass

    in_stream: IO[bytes] = sys.stdin.buffer
    out_stream: IO[bytes] = sys.stdout.buffer
    # Any accidental print() in dependencies goes to stderr instead of corrupting binary stdout framing.
    sys.stdout = sys.stderr
    return in_stream, out_stream


def main() -> int:
    """Initialize Container and enter native messaging loop."""
    logger = _configure_logging()
    in_stream, out_stream = _prepare_stdio_streams()

    try:
        from app.application.container import Container
        from app.infrastructure.browser.native_host import NativeMessagingHost
        from app.infrastructure.configuration.settings_store import SettingsStore

        settings = SettingsStore.load()
        container = Container(settings)
        host = NativeMessagingHost(
            container,
            in_stream=in_stream,
            out_stream=out_stream,
        )
        logger.info("Native messaging host started (pid=%s)", os.getpid())
        host.run_loop()
        logger.info("Native messaging host exiting cleanly")
        return 0
    except Exception:
        logger.exception("Native messaging host terminated due to fatal error")
        return 1


if __name__ == "__main__":
    sys.exit(main())
