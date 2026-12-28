"""Dependency injection container wiring all architectural layers."""

from __future__ import annotations

from pathlib import Path

from app.application.download_registration_service import DownloadRegistrationService
from app.application.signals.download_signals import DownloadSignalEmitter
from app.domain.downloads.interfaces.repositories import (
    DownloadRepository,
    SegmentRepository,
)
from app.domain.downloads.value_objects.ids import create_queue_id
from app.engine.manager.download_manager import DownloadManager
from app.engine.manager.queue_manager import DownloadQueue, QueueManager
from app.infrastructure.configuration.app_settings import AppSettings
from app.infrastructure.configuration.settings_store import SettingsStore
from app.infrastructure.filesystem.manifest_storage import JsonManifestStorage
from app.infrastructure.networking.http_stream_client import HttpStreamClient
from app.infrastructure.persistence.database import (
    create_session_factory,
    create_sqlite_engine,
    init_database,
)
from app.infrastructure.persistence.repositories import (
    SqlDownloadRepository,
    SqlSegmentRepository,
)


class Container:
    """Explicit dependency injection container."""

    def __init__(self, settings: AppSettings | None = None) -> None:
        self.settings: AppSettings = settings or AppSettings()

        # Database & Repositories
        self.engine = create_sqlite_engine(self.settings.db_path)
        init_database(self.engine)
        self.session_factory = create_session_factory(self.engine)

        self.download_repo: DownloadRepository = SqlDownloadRepository(self.session_factory)
        self.segment_repo: SegmentRepository = SqlSegmentRepository(self.session_factory, self.settings.temp_dir)
        self.manifest_storage = JsonManifestStorage(self.settings.temp_dir)

        # Networking & Signal Adapters
        self.http_client = HttpStreamClient()
        self.signal_emitter = DownloadSignalEmitter()

        # Engine
        self.download_manager = DownloadManager(
            download_repo=self.download_repo,
            segment_repo=self.segment_repo,
            manifest_storage=self.manifest_storage,
            http_client=self.http_client,
            progress_reporter=self.signal_emitter,
            max_active_downloads=self.settings.max_concurrent_downloads,
            global_speed_limit_bps=self.settings.global_speed_limit_bps,
            live_stream_max_duration_minutes=self.settings.live_stream_max_duration_minutes,
        )

        self.queue_manager = QueueManager(
            download_manager=self.download_manager,
            download_repo=self.download_repo,
            max_global_concurrent=self.settings.max_concurrent_downloads,
        )
        self.default_queue_id = create_queue_id()
        self.queue_manager.register_queue(
            DownloadQueue(
                id=self.default_queue_id,
                name="Default",
                max_concurrent=self.settings.max_concurrent_downloads,
            )
        )
        self.queue_manager.start_queue(self.default_queue_id)
        self.queue_manager.start_scheduler()
        self.signal_emitter.download_completed.connect(
            lambda _id: self.queue_manager.tick()  # pyrefly: ignore[implicit-any-lambda]
        )

        self.download_registration_service = DownloadRegistrationService(
            download_repo=self.download_repo,
            queue_manager=self.queue_manager,
            default_queue_id=self.default_queue_id,
        )

    def save_settings(self, path: Path | None = None) -> None:
        """Persist the current in-memory settings to disk (BRIDGE-01)."""
        SettingsStore.save(self.settings, path)

    def apply_settings(self) -> None:
        """Propagate current in-memory settings to engine objects that captured
        scalar config at construction time and otherwise have no live effect (UI-04)."""
        self.download_manager.max_active_downloads = self.settings.max_concurrent_downloads
        self.download_manager.set_global_speed_limit(self.settings.global_speed_limit_bps)
        self.download_manager.live_stream_max_duration_minutes = (
            self.settings.live_stream_max_duration_minutes
        )

        self.queue_manager.max_global_concurrent = self.settings.max_concurrent_downloads
        default_queue = self.queue_manager.get_queue(self.default_queue_id)
        if default_queue is not None:
            default_queue.max_concurrent = self.settings.max_concurrent_downloads
