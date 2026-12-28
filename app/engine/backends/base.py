"""Download backend interface."""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from enum import Enum

from app.domain.downloads.entities.download import Download
from app.domain.downloads.interfaces.progress_reporter import ProgressReporter
from app.infrastructure.networking.http_stream_client import HttpStreamClient


class BackendResult(Enum):
    """Outcome of a specialized backend's `execute()` call.

    Needed (ENGINE-07) because a plain `bool` return can't tell a cooperative
    pause apart from an outright cancel, so the orchestrator used to force
    every non-success outcome to CANCELLED — pausing one of these downloads
    did nothing to the backend and the UI got stuck on "Pausing".
    """

    COMPLETED = "COMPLETED"
    PAUSED = "PAUSED"
    CANCELLED = "CANCELLED"


class DownloadBackend(ABC):
    """Base class for specialized media download backends (HLS, DASH, YouTube)."""

    @abstractmethod
    def execute(
        self,
        download: Download,
        cancel_event: threading.Event,
        pause_event: threading.Event,
        http_client: HttpStreamClient,
        progress_reporter: ProgressReporter | None = None,
        live_cap_seconds: float | None = None,
    ) -> BackendResult:
        """Execute the download to `download.final_path`.

        `http_client` is the engine's shared `HttpStreamClient`, so backends
        that fetch their own HTTP segments (Mux, and HLS/DASH once their own
        segment-level rewrite lands) reuse the same networking stack as the
        standard engine instead of rolling their own.

        `live_cap_seconds` only applies when `download.is_live` is set and a
        backend supports it (HLS/DASH's segment-fetch loop); backends that
        don't support it simply ignore the parameter.
        """
