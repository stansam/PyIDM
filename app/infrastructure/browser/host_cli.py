"""CLI launcher for PyIDM Native Messaging Host."""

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
        formatter = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
        )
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
        from app.infrastructure.configuration.app_settings import AppSettings

        settings = AppSettings()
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
