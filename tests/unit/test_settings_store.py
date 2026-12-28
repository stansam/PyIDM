"""Unit tests for SettingsStore (BRIDGE-01): persistence and API-key generation."""

from pathlib import Path

from app.infrastructure.configuration.app_settings import AppSettings
from app.infrastructure.configuration.settings_store import (
    _INSECURE_DEFAULT_API_KEY,
    SettingsStore,
)


def test_load_generates_random_key_and_persists_on_first_run(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    assert not path.exists()

    settings = SettingsStore.load(path)

    assert settings.api_secret_key != _INSECURE_DEFAULT_API_KEY
    assert len(settings.api_secret_key) > 16
    assert path.exists()

    # The generated key was actually written to disk, not just held in memory.
    reloaded = SettingsStore.load(path)
    assert reloaded.api_secret_key == settings.api_secret_key


def test_load_round_trips_a_previously_saved_setting(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    original = SettingsStore.load(path)
    original.max_concurrent_downloads = 7
    original.theme = "light"
    SettingsStore.save(original, path)

    reloaded = SettingsStore.load(path)

    assert reloaded.max_concurrent_downloads == 7
    assert reloaded.theme == "light"
    assert reloaded.api_secret_key == original.api_secret_key


def test_load_migrates_an_install_still_on_the_insecure_hardcoded_key(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    stale = AppSettings(api_secret_key=_INSECURE_DEFAULT_API_KEY)
    SettingsStore.save(stale, path)

    migrated = SettingsStore.load(path)

    assert migrated.api_secret_key != _INSECURE_DEFAULT_API_KEY


def test_load_falls_back_to_defaults_on_corrupted_file(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("{ not valid json ]]", encoding="utf-8")

    settings = SettingsStore.load(path)

    assert settings.max_concurrent_downloads == AppSettings().max_concurrent_downloads
    assert settings.api_secret_key != _INSECURE_DEFAULT_API_KEY


def test_save_is_atomic_and_does_not_leave_a_tmp_file(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    SettingsStore.save(AppSettings(), path)

    assert path.exists()
    assert not path.with_suffix(".tmp").exists()
