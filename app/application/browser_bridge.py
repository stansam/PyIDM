"""Narrow interface describing exactly what the browser-extension bridge
(`server.py`'s FastAPI app, `native_host.py`'s native-messaging handler)
needs from the application layer -- ARCH-02.

Both modules used to take a full `Container` parameter even though between
them they only ever touch 6 of its attributes; the rest (the SQLAlchemy
engine/session factory, `queue_manager`, `manifest_storage`, `segment_repo`,
...) is DI-root plumbing they have no business depending on. `Container`
already satisfies this structurally (Python `Protocol`s use duck typing),
so no change to `Container` itself is needed -- only the type hints at the
two call sites.
"""

from __future__ import annotations

from typing import Protocol

from app.application.download_registration_service import DownloadRegistrationService
from app.application.signals.download_signals import DownloadSignalEmitter
from app.domain.downloads.interfaces.repositories import DownloadRepository
from app.engine.manager.download_manager import DownloadManager
from app.infrastructure.configuration.app_settings import AppSettings
from app.infrastructure.networking.http_stream_client import HttpStreamClient


class BrowserBridgeContext(Protocol):
    """Everything the browser bridge needs to confirm, register, and report
    on a browser-initiated download."""

    settings: AppSettings
    signal_emitter: DownloadSignalEmitter
    download_registration_service: DownloadRegistrationService
    http_client: HttpStreamClient
    download_manager: DownloadManager
    download_repo: DownloadRepository
