"""Unit tests for Native Messaging Host manifest generation, validation, and registry paths."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.infrastructure.browser.registration import (
    DEFAULT_CHROMIUM_EXTENSION_ID,
    EXTENSION_DISPLAY_NAME,
    FIREFOX_EXTENSION_ID,
    HOST_NAME,
    WINDOWS_REGISTRY_PATHS,
    compute_chromium_extension_id,
    create_host_manifests,
    discover_installed_chromium_extension_ids,
    get_browser_status,
    get_firefox_extension_id,
    normalize_chromium_origin,
    register_all_browsers,
    resolve_chromium_allowed_origins,
    validate_manifest,
)


def test_create_host_manifests_with_spaces_and_valid_origins(tmp_path: Path) -> None:
    manifest_dir = tmp_path / "native dir with spaces"
    fake_python = tmp_path / "Python 311" / "python.exe"
    fake_python.parent.mkdir(parents=True, exist_ok=True)
    fake_python.write_text("", encoding="utf-8")

    chromium_manifest, firefox_manifest = create_host_manifests(
        manifest_dir=manifest_dir,
        python_exe=fake_python,
        include_discovered=False,
    )

    assert chromium_manifest.exists()
    assert firefox_manifest.exists()

    # Verify Chromium manifest (NO wildcards allowed)
    c_data = json.loads(chromium_manifest.read_text(encoding="utf-8"))
    assert c_data["name"] == HOST_NAME
    assert c_data["type"] == "stdio"
    assert c_data["allowed_origins"] == [
        f"chrome-extension://{DEFAULT_CHROMIUM_EXTENSION_ID}/"
    ]
    assert "chrome-extension://*" not in c_data["allowed_origins"]
    launcher = Path(c_data["path"])
    assert launcher.is_file()
    launcher_text = launcher.read_text(encoding="utf-8")
    assert "PYTHONPATH" in launcher_text
    assert str(fake_python.resolve()) in launcher_text

    ok_chrome, chrome_issues = validate_manifest(chromium_manifest, "chrome")
    assert ok_chrome, chrome_issues

    # Verify Firefox manifest matches manifest.firefox.json ID
    f_data = json.loads(firefox_manifest.read_text(encoding="utf-8"))
    assert f_data["name"] == HOST_NAME
    assert f_data["type"] == "stdio"
    assert f_data["allowed_extensions"] == [get_firefox_extension_id()]
    assert FIREFOX_EXTENSION_ID == get_firefox_extension_id()

    ok_ff, ff_issues = validate_manifest(firefox_manifest, "firefox")
    assert ok_ff, ff_issues


def test_chromium_extension_id_derivation_and_normalization(tmp_path: Path) -> None:
    ext_manifest = (
        Path(__file__).resolve().parents[2]
        / "browser_extensions"
        / "src"
        / "manifests"
        / "manifest.chromium.json"
    )
    data = json.loads(ext_manifest.read_text(encoding="utf-8"))
    assert isinstance(data.get("key"), str)
    computed = compute_chromium_extension_id(data["key"])
    assert computed == DEFAULT_CHROMIUM_EXTENSION_ID

    assert (
        normalize_chromium_origin(DEFAULT_CHROMIUM_EXTENSION_ID)
        == f"chrome-extension://{DEFAULT_CHROMIUM_EXTENSION_ID}/"
    )
    assert (
        normalize_chromium_origin(f"chrome-extension://{DEFAULT_CHROMIUM_EXTENSION_ID}")
        == f"chrome-extension://{DEFAULT_CHROMIUM_EXTENSION_ID}/"
    )
    assert normalize_chromium_origin("chrome-extension://*") is None
    assert normalize_chromium_origin("not-an-id") is None

    # Discovers unpacked extension ID from Chromium Preferences
    user_data = tmp_path / "Chrome" / "User Data"
    profile = user_data / "Profile 8"
    profile.mkdir(parents=True)
    discovered_id = "miadlbnoogbfiifpgdmcnmejgiakkgkn"
    prefs = {
        "extensions": {
            "settings": {
                discovered_id: {
                    "path": "C:\\workspace\\PyIDM\\browser_extensions\\chrome",
                    "manifest": {"name": EXTENSION_DISPLAY_NAME},
                }
            }
        }
    }
    (profile / "Secure Preferences").write_text(json.dumps(prefs), encoding="utf-8")
    assert discover_installed_chromium_extension_ids([user_data]) == [discovered_id]

    origins = resolve_chromium_allowed_origins(
        extension_ids=[discovered_id],
        include_discovered=False,
    )
    assert f"chrome-extension://{discovered_id}/" in origins
    assert f"chrome-extension://{DEFAULT_CHROMIUM_EXTENSION_ID}/" in origins


def test_validate_manifest_detects_missing_and_invalid_fields(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    ok, issues = validate_manifest(missing, "chrome")
    assert not ok
    assert any("missing" in issue.lower() for issue in issues)

    # Wildcard origin + missing launcher executable
    bad_manifest = tmp_path / "bad.json"
    bad_manifest.write_text(
        json.dumps(
            {
                "name": HOST_NAME,
                "path": str(tmp_path / "nonexistent.bat"),
                "type": "stdio",
                "allowed_origins": ["chrome-extension://*"],
            }
        ),
        encoding="utf-8",
    )
    ok_bad, bad_issues = validate_manifest(bad_manifest, "chrome")
    assert not ok_bad
    assert any("does not exist" in issue for issue in bad_issues)
    assert any("wildcards not allowed" in issue for issue in bad_issues)


def test_windows_registry_paths_coverage() -> None:
    assert "chrome" in WINDOWS_REGISTRY_PATHS
    assert "edge" in WINDOWS_REGISTRY_PATHS
    assert "brave" in WINDOWS_REGISTRY_PATHS
    assert "opera" in WINDOWS_REGISTRY_PATHS
    assert "firefox" in WINDOWS_REGISTRY_PATHS
    assert "BraveSoftware" in WINDOWS_REGISTRY_PATHS["brave"]


def test_repeated_registration_idempotent_with_mocked_winreg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows registry test only applicable on win32")

    import winreg

    store: dict[str, str] = {}

    class FakeKey:
        def __init__(self, full_key: str) -> None:
            self.full_key = full_key

        def __enter__(self) -> FakeKey:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake_create_key_ex(_root: int, sub_key: str, _res: int, _acc: int) -> FakeKey:
        return FakeKey(sub_key)

    def fake_set_value_ex(
        key: FakeKey, value_name: str, _res: int, _typ: int, data: str
    ) -> None:
        assert value_name == ""
        store[key.full_key] = data

    def fake_open_key(_root: int, sub_key: str, _res: int, _acc: int) -> FakeKey:
        if sub_key not in store:
            raise FileNotFoundError(sub_key)
        return FakeKey(sub_key)

    def fake_query_value_ex(key: FakeKey, _name: str) -> tuple[str, int]:
        return store[key.full_key], winreg.REG_SZ

    monkeypatch.setattr(winreg, "CreateKeyEx", fake_create_key_ex)
    monkeypatch.setattr(winreg, "SetValueEx", fake_set_value_ex)
    monkeypatch.setattr(winreg, "OpenKey", fake_open_key)
    monkeypatch.setattr(winreg, "QueryValueEx", fake_query_value_ex)

    res1 = register_all_browsers(manifest_dir=tmp_path)
    res2 = register_all_browsers(manifest_dir=tmp_path)
    assert all(res1.values())
    assert all(res2.values())
    assert len(store) == len(WINDOWS_REGISTRY_PATHS)

    status = get_browser_status()
    assert all(status.values())
    _ = MagicMock  # keep unused import free
