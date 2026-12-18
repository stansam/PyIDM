"""Download backend interface."""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod

from app.domain.downloads.entities.download import Download
from app.domain.downloads.interfaces.progress_reporter import ProgressReporter


class DownloadBackend(ABC):
    """Base class for specialized media download backends (HLS, DASH, YouTube)."""

    @abstractmethod
    def execute(
        self,
        download: Download,
        cancel_event: threading.Event,
        progress_reporter: ProgressReporter | None = None,
    ) -> bool:
        """Execute the download to `download.final_path`. Returns True on completion."""
