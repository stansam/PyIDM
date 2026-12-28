"""Integration tests for Container.save_settings/apply_settings (BRIDGE-01, UI-04)."""

from pathlib import Path
from typing import Any

from app.application.container import Container
from app.infrastructure.configuration.app_settings import AppSettings
from app.infrastructure.configuration.settings_store import SettingsStore


def _make_container(tmp_path: Path, **settings_overrides: Any) -> Container:
    settings = AppSettings(
        download_dir=tmp_path / "downloads",
        temp_dir=tmp_path / "temp",
        db_path=tmp_path / "test.db",
        **settings_overrides,
    )
    return Container(settings)


def test_save_settings_persists_current_in_memory_state(tmp_path: Path) -> None:
    container = _make_container(tmp_path)
    try:
        settings_path = tmp_path / "settings.json"
        container.settings.max_concurrent_downloads = 9
        container.save_settings(settings_path)

        reloaded = SettingsStore.load(settings_path)
        assert reloaded.max_concurrent_downloads == 9
    finally:
        container.queue_manager.stop_scheduler()
        container.http_client.close()


def test_apply_settings_propagates_concurrency_cap_live(tmp_path: Path) -> None:
    container = _make_container(tmp_path, max_concurrent_downloads=3)
    try:
        assert container.download_manager.max_active_downloads == 3
        assert container.queue_manager.max_global_concurrent == 3

        container.settings.max_concurrent_downloads = 1
        container.apply_settings()

        assert container.download_manager.max_active_downloads == 1
        assert container.queue_manager.max_global_concurrent == 1
        default_queue = container.queue_manager.get_queue(container.default_queue_id)
        assert default_queue is not None
        assert default_queue.max_concurrent == 1
    finally:
        container.queue_manager.stop_scheduler()
        container.http_client.close()


def test_apply_settings_propagates_global_speed_limit_live(tmp_path: Path) -> None:
    container = _make_container(tmp_path)
    try:
        assert container.download_manager._speed_limiter is None

        container.settings.global_speed_limit_bps = 500_000
        container.apply_settings()
        assert container.download_manager._speed_limiter is not None

        container.settings.global_speed_limit_bps = None
        container.apply_settings()
        assert container.download_manager._speed_limiter is None
    finally:
        container.queue_manager.stop_scheduler()
        container.http_client.close()
