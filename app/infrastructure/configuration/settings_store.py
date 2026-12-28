"""File-backed persistence for AppSettings (BRIDGE-01).

Without this, every Settings change (port, theme, concurrency limits, the API
secret key...) was lost on restart, and the API secret key was a static,
non-random, hardcoded default shared by every install.
"""

from __future__ import annotations

import json
import secrets
from pathlib import Path

from app.infrastructure.configuration.app_settings import AppSettings

_INSECURE_DEFAULT_API_KEY = "pyidm-local-dev-secret-key-256"


class SettingsStore:
    """Loads and saves AppSettings as JSON at a fixed location on disk."""

    @staticmethod
    def default_path() -> Path:
        return Path.home() / ".pyidm" / "settings.json"

    @classmethod
    def load(cls, path: Path | None = None) -> AppSettings:
        """Load settings from disk, falling back to defaults if the file is
        missing or unreadable. Generates a fresh random API key in place of the
        hardcoded default on first run (or when migrating an older install that
        never had one persisted), then saves the result back to disk.
        """
        path = path or cls.default_path()
        raw_data: dict[str, object] = {}
        if path.exists():
            try:
                parsed = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    raw_data = parsed
            except (OSError, ValueError):
                raw_data = {}

        settings = AppSettings.model_validate(raw_data) if raw_data else AppSettings()

        if not settings.api_secret_key or settings.api_secret_key == _INSECURE_DEFAULT_API_KEY:
            settings.api_secret_key = secrets.token_urlsafe(32)

        cls.save(settings, path)
        return settings

    @staticmethod
    def save(settings: AppSettings, path: Path | None = None) -> None:
        """Atomically write settings to disk as JSON."""
        path = path or SettingsStore.default_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(".tmp")
        tmp_path.write_text(settings.model_dump_json(indent=2), encoding="utf-8")
        tmp_path.replace(path)
