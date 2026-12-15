"""Automated registration of PyIDM Native Messaging Host across browsers."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("PyIDM.BrowserRegistration")

HOST_NAME = "com.pyidm.native.host"
EXTENSION_DISPLAY_NAME = "PyIDM Integration"
DEFAULT_CHROMIUM_EXTENSION_ID = "deccplbkgpgogoghgjjnhcnhomnkiblp"
FIREFOX_EXTENSION_ID = "pyidm@pyidm.local"

_CHROMIUM_ID_RE = re.compile(r"^[a-p]{32}$")
_CHROMIUM_ORIGIN_RE = re.compile(r"^chrome-extension://([a-p]{32})/$")

# Windows HKCU Registry Paths for all supported browsers
WINDOWS_REGISTRY_PATHS: dict[str, str] = {
    "chrome": r"Software\Google\Chrome\NativeMessagingHosts",
    "edge": r"Software\Microsoft\Edge\NativeMessagingHosts",
    "brave": r"Software\BraveSoftware\Brave-Browser\NativeMessagingHosts",
    "opera": r"Software\Opera Software\NativeMessagingHosts",
    "firefox": r"Software\Mozilla\NativeMessagingHosts",
}

# Linux Native Messaging Paths
LINUX_USER_PATHS: dict[str, str] = {
    "chrome": "~/.config/google-chrome/NativeMessagingHosts",
    "edge": "~/.config/microsoft-edge/NativeMessagingHosts",
    "brave": "~/.config/BraveSoftware/Brave-Browser/NativeMessagingHosts",
    "opera": "~/.config/opera/NativeMessagingHosts",
    "firefox": "~/.mozilla/native-messaging-hosts",
}


@dataclass(frozen=True)
class BrowserRegistrationDetail:
    """Validation result for a single browser's native messaging registration."""

    browser: str
    registered: bool
    manifest_path: Path | None
    launcher_path: Path | None
    issues: tuple[str, ...]


def get_project_root() -> Path:
    """Return the PyIDM repository root directory."""
    return Path(__file__).resolve().parents[3]


def get_default_manifest_dir() -> Path:
    """Return default directory storing native host manifests."""
    base = Path.home() / ".pyidm" / "native_messaging"
    base.mkdir(parents=True, exist_ok=True)
    return base


def compute_chromium_extension_id(manifest_key_b64: str) -> str | None:
    """Compute a 32-char Chromium extension ID from a Base64 SPKI manifest key."""
    cleaned = manifest_key_b64.strip()
    if not cleaned:
        return None
    try:
        der_bytes = base64.b64decode(cleaned, validate=True)
    except Exception:
        return None
    if not der_bytes:
        return None
    digest = hashlib.sha256(der_bytes).digest()[:16]
    return "".join(chr(ord("a") + (b >> 4)) + chr(ord("a") + (b & 0x0F)) for b in digest)


def normalize_chromium_origin(value: str) -> str | None:
    """Normalize a bare extension ID or origin string into chrome-extension://<id>/."""
    raw = value.strip()
    if not raw:
        return None
    origin_match = _CHROMIUM_ORIGIN_RE.match(raw)
    if origin_match:
        return f"chrome-extension://{origin_match.group(1)}/"
    if raw.startswith("chrome-extension://"):
        candidate = raw[len("chrome-extension://") :].rstrip("/")
        if _CHROMIUM_ID_RE.match(candidate):
            return f"chrome-extension://{candidate}/"
        return None
    if _CHROMIUM_ID_RE.match(raw):
        return f"chrome-extension://{raw}/"
    return None


def _get_manifest_chromium_key_id(project_root: Path | None = None) -> str | None:
    root = project_root or get_project_root()
    candidates = (
        root / "browser_extensions" / "src" / "manifests" / "manifest.chromium.json",
        root / "browser_extensions" / "dist" / "chromium" / "manifest.json",
        root / "browser_extensions" / "chrome" / "manifest.json",
    )
    for manifest_file in candidates:
        if not manifest_file.is_file():
            continue
        try:
            data = json.loads(manifest_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        key_val = data.get("key")
        if isinstance(key_val, str):
            ext_id = compute_chromium_extension_id(key_val)
            if ext_id:
                return ext_id
    return None


def get_firefox_extension_id(project_root: Path | None = None) -> str:
    """Read the Firefox Gecko extension ID from manifest.firefox.json with safe fallback."""
    root = project_root or get_project_root()
    candidates = (
        root / "browser_extensions" / "src" / "manifests" / "manifest.firefox.json",
        root / "browser_extensions" / "dist" / "firefox" / "manifest.json",
    )
    for manifest_file in candidates:
        if not manifest_file.is_file():
            continue
        try:
            data = json.loads(manifest_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        bss = data.get("browser_specific_settings")
        if isinstance(bss, dict):
            gecko = bss.get("gecko")
            if isinstance(gecko, dict):
                ext_id = gecko.get("id")
                if isinstance(ext_id, str) and ext_id.strip():
                    return ext_id.strip()
    return FIREFOX_EXTENSION_ID


def _chromium_user_data_roots() -> list[Path]:
    """Return existing Chromium-family user data directories on this machine."""
    roots: list[Path] = []
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        app_data = os.environ.get("APPDATA")
        if local_app_data:
            base = Path(local_app_data)
            roots.extend(
                [
                    base / "Google" / "Chrome" / "User Data",
                    base / "Microsoft" / "Edge" / "User Data",
                    base / "BraveSoftware" / "Brave-Browser" / "User Data",
                ]
            )
        if app_data:
            roots.append(Path(app_data) / "Opera Software" / "Opera Stable")
    else:
        home = Path.home()
        roots.extend(
            [
                home / ".config" / "google-chrome",
                home / ".config" / "chromium",
                home / ".config" / "microsoft-edge",
                home / ".config" / "BraveSoftware" / "Brave-Browser",
                home / ".config" / "opera",
            ]
        )
    return [r for r in roots if r.is_dir()]


def discover_installed_chromium_extension_ids(
    user_data_roots: Sequence[Path] | None = None,
) -> list[str]:
    """Scan Chromium profile preferences for installed PyIDM extension IDs."""
    discovered: list[str] = []
    roots = list(user_data_roots) if user_data_roots is not None else _chromium_user_data_roots()

    for root_dir in roots:
        if not root_dir.is_dir():
            continue
        profile_dirs = [root_dir]
        try:
            for child in root_dir.iterdir():
                if child.is_dir():
                    profile_dirs.append(child)
        except OSError:
            continue

        for profile_dir in profile_dirs:
            for pref_name in ("Secure Preferences", "Preferences"):
                pref_file = profile_dir / pref_name
                if not pref_file.is_file():
                    continue
                try:
                    raw = pref_file.read_text(encoding="utf-8", errors="ignore")
                    if "PyIDM" not in raw and "browser_extensions" not in raw:
                        continue
                    data = json.loads(raw)
                except Exception:
                    continue
                extensions_obj = data.get("extensions")
                if not isinstance(extensions_obj, dict):
                    continue
                settings_obj = extensions_obj.get("settings")
                if not isinstance(settings_obj, dict):
                    continue
                for ext_id, entry in settings_obj.items():
                    if not isinstance(ext_id, str) or not _CHROMIUM_ID_RE.match(ext_id):
                        continue
                    if not isinstance(entry, dict):
                        continue
                    path_val = str(entry.get("path", ""))
                    manifest = entry.get("manifest")
                    name_val = (
                        str(manifest.get("name", "")) if isinstance(manifest, dict) else ""
                    )
                    if (
                        name_val == EXTENSION_DISPLAY_NAME
                        or "pyidm" in path_val.lower()
                    ) and ext_id not in discovered:
                        discovered.append(ext_id)
    return discovered


def resolve_chromium_allowed_origins(
    extension_ids: Sequence[str] | None = None,
    project_root: Path | None = None,
    include_discovered: bool = True,
) -> list[str]:
    """Build deduplicated, validated chrome-extension://<id>/ origins list."""
    origins: list[str] = []

    def add_candidate(candidate: str | None) -> None:
        if not candidate:
            return
        origin = normalize_chromium_origin(candidate)
        if origin and origin not in origins:
            origins.append(origin)

    # 1. Explicit caller-supplied IDs
    if extension_ids:
        for ext_id in extension_ids:
            add_candidate(ext_id)

    # 2. Environment variable overrides (comma-separated)
    env_ids = os.environ.get("PYIDM_CHROME_EXTENSION_IDS", "")
    if env_ids:
        for part in env_ids.split(","):
            add_candidate(part)

    # 3. Deterministic ID from manifest.chromium.json "key"
    add_candidate(_get_manifest_chromium_key_id(project_root) or DEFAULT_CHROMIUM_EXTENSION_ID)

    # 4. Any already-loaded unpacked PyIDM extension IDs in local browser profiles
    if include_discovered:
        for discovered_id in discover_installed_chromium_extension_ids():
            add_candidate(discovered_id)

    return origins


def _resolve_python_executable(python_exe: Path | None) -> Path:
    py_executable = (python_exe or Path(sys.executable)).resolve()
    # Native messaging requires working stdin/stdout pipes; pythonw.exe detaches stdio on Windows.
    if sys.platform == "win32" and py_executable.name.lower() == "pythonw.exe":
        console_py = py_executable.with_name("python.exe")
        if console_py.is_file():
            return console_py
    return py_executable


def create_host_manifests(
    manifest_dir: Path | None = None,
    python_exe: Path | None = None,
    extension_ids: Sequence[str] | None = None,
    project_root: Path | None = None,
    include_discovered: bool = True,
) -> tuple[Path, Path]:
    """Generate launcher scripts and JSON manifests for Chromium and Firefox.

    Returns (chromium_manifest_path, firefox_manifest_path).
    """
    target_dir = (manifest_dir or get_default_manifest_dir()).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    root_dir = (project_root or get_project_root()).resolve()
    py_executable = _resolve_python_executable(python_exe)
    host_cli_path = (root_dir / "app" / "infrastructure" / "browser" / "host_cli.py").resolve()
    is_frozen = getattr(sys, "frozen", False) and python_exe is None

    launcher_path: Path
    if sys.platform == "win32":
        launcher_path = target_dir / "pyidm_host.bat"
        if is_frozen:
            cmd_line = f'"{py_executable}" --native-host %*'
        elif host_cli_path.is_file():
            cmd_line = f'"{py_executable}" -u "{host_cli_path}" %*'
        else:
            cmd_line = f'"{py_executable}" -u -m app.infrastructure.browser.host_cli %*'

        launcher_lines = [
            "@echo off",
            "setlocal",
            f'set "PYTHONPATH={root_dir}"',
            cmd_line,
            "",
        ]
        with launcher_path.open("w", encoding="utf-8", newline="\r\n") as fh:
            fh.write("\n".join(launcher_lines))
    else:
        launcher_path = target_dir / "pyidm_host.sh"
        if is_frozen:
            cmd_line = f'exec "{py_executable}" --native-host "$@"'
        elif host_cli_path.is_file():
            cmd_line = f'exec "{py_executable}" -u "{host_cli_path}" "$@"'
        else:
            cmd_line = f'exec "{py_executable}" -u -m app.infrastructure.browser.host_cli "$@"'

        launcher_content = (
            "#!/bin/sh\n"
            f'export PYTHONPATH="{root_dir}${{PYTHONPATH:+:$PYTHONPATH}}"\n'
            f"{cmd_line}\n"
        )
        launcher_path.write_text(launcher_content, encoding="utf-8")
        launcher_path.chmod(0o755)

    allowed_origins = resolve_chromium_allowed_origins(
        extension_ids=extension_ids,
        project_root=root_dir,
        include_discovered=include_discovered,
    )
    firefox_ext_id = get_firefox_extension_id(root_dir)

    # 1. Chromium Family Manifest (Chrome, Edge, Brave, Opera)
    chromium_manifest = {
        "name": HOST_NAME,
        "description": "PyIDM Native Messaging Host for Media Detection",
        "path": str(launcher_path.resolve()),
        "type": "stdio",
        "allowed_origins": allowed_origins,
    }
    chromium_path = target_dir / f"{HOST_NAME}_chromium.json"
    chromium_path.write_text(
        json.dumps(chromium_manifest, indent=2) + "\n", encoding="utf-8"
    )

    # 2. Firefox Manifest
    firefox_manifest = {
        "name": HOST_NAME,
        "description": "PyIDM Native Messaging Host for Media Detection",
        "path": str(launcher_path.resolve()),
        "type": "stdio",
        "allowed_extensions": [
            firefox_ext_id,
        ],
    }
    firefox_path = target_dir / f"{HOST_NAME}_firefox.json"
    firefox_path.write_text(
        json.dumps(firefox_manifest, indent=2) + "\n", encoding="utf-8"
    )

    return chromium_path, firefox_path


def validate_manifest(manifest_path: Path, browser: str) -> tuple[bool, tuple[str, ...]]:
    """Validate an on-disk native messaging host manifest against browser specs."""
    issues: list[str] = []
    if not manifest_path.is_file():
        return False, (f"Manifest file missing: {manifest_path}",)

    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as ex:
        return False, (f"Invalid JSON in manifest {manifest_path}: {ex}",)

    if not isinstance(data, dict):
        return False, ("Manifest root must be a JSON object",)

    if data.get("name") != HOST_NAME:
        issues.append(f"Manifest 'name' must be '{HOST_NAME}'")
    if data.get("type") != "stdio":
        issues.append("Manifest 'type' must be 'stdio'")

    host_path_raw = data.get("path")
    if not isinstance(host_path_raw, str) or not host_path_raw.strip():
        issues.append("Manifest 'path' is missing or empty")
    else:
        host_path = Path(host_path_raw)
        if not host_path.is_absolute():
            host_path = (manifest_path.parent / host_path).resolve()
        if not host_path.is_file():
            issues.append(f"Native host launcher/executable does not exist: {host_path}")

    if browser.lower() == "firefox":
        allowed_ext = data.get("allowed_extensions")
        if not isinstance(allowed_ext, list) or not allowed_ext:
            issues.append("Firefox manifest requires non-empty 'allowed_extensions'")
        else:
            valid_ids = [x for x in allowed_ext if isinstance(x, str) and x.strip()]
            if not valid_ids:
                issues.append("Firefox 'allowed_extensions' contains no valid IDs")
            expected_ff_id = get_firefox_extension_id()
            if expected_ff_id not in valid_ids:
                issues.append(
                    f"Firefox 'allowed_extensions' missing '{expected_ff_id}'"
                )
        if "allowed_origins" in data:
            issues.append("Firefox manifest must not include 'allowed_origins'")
    else:
        allowed_origins = data.get("allowed_origins")
        if not isinstance(allowed_origins, list) or not allowed_origins:
            issues.append("Chromium manifest requires non-empty 'allowed_origins'")
        else:
            for origin in allowed_origins:
                if not isinstance(origin, str) or not _CHROMIUM_ORIGIN_RE.match(origin):
                    issues.append(
                        f"Invalid Chromium allowed_origin '{origin}' (wildcards not allowed)"
                    )
        if "allowed_extensions" in data:
            issues.append("Chromium manifest must not include 'allowed_extensions'")

    return len(issues) == 0, tuple(issues)


def register_windows_registry(browser: str, manifest_path: Path) -> bool:
    """Register manifest path in Windows Registry under HKCU."""
    if sys.platform != "win32":
        return False

    import winreg

    sub_key = WINDOWS_REGISTRY_PATHS.get(browser.lower())
    if not sub_key:
        return False

    full_key = f"{sub_key}\\{HOST_NAME}"
    try:
        access = winreg.KEY_WRITE | getattr(winreg, "KEY_WOW64_64KEY", 0)
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, full_key, 0, access
        ) as key:
            winreg.SetValueEx(
                key,
                "",  # (Default) value
                0,
                winreg.REG_SZ,
                str(manifest_path.resolve()),
            )
        return True
    except Exception as ex:
        logger.error("Failed to register registry key for %s: %s", browser, ex)
        return False


def unregister_windows_registry(browser: str) -> bool:
    """Remove manifest registration key from Windows Registry under HKCU."""
    if sys.platform != "win32":
        return False

    import winreg

    sub_key = WINDOWS_REGISTRY_PATHS.get(browser.lower())
    if not sub_key:
        return False

    try:
        access = winreg.KEY_ALL_ACCESS | getattr(winreg, "KEY_WOW64_64KEY", 0)
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, sub_key, 0, access
        ) as parent_key:
            winreg.DeleteKey(parent_key, HOST_NAME)
        return True
    except FileNotFoundError:
        return True
    except Exception as ex:
        logger.error("Failed to unregister registry key for %s: %s", browser, ex)
        return False


def register_all_browsers(
    manifest_dir: Path | None = None,
    extension_ids: Sequence[str] | None = None,
) -> dict[str, bool]:
    """Register PyIDM Native Messaging Host across Chrome, Edge, Brave, Opera, and Firefox."""
    chromium_path, firefox_path = create_host_manifests(
        manifest_dir=manifest_dir,
        extension_ids=extension_ids,
    )
    results: dict[str, bool] = {}

    if sys.platform == "win32":
        for browser in ("chrome", "edge", "brave", "opera"):
            results[browser] = register_windows_registry(browser, chromium_path)
        results["firefox"] = register_windows_registry("firefox", firefox_path)
    else:
        # Linux / Unix file copies
        for browser in ("chrome", "edge", "brave", "opera"):
            target_dir = Path(os.path.expanduser(LINUX_USER_PATHS[browser]))
            try:
                target_dir.mkdir(parents=True, exist_ok=True)
                target_file = target_dir / f"{HOST_NAME}.json"
                target_file.write_text(
                    chromium_path.read_text(encoding="utf-8"), encoding="utf-8"
                )
                results[browser] = True
            except Exception:
                results[browser] = False

        ff_dir = Path(os.path.expanduser(LINUX_USER_PATHS["firefox"]))
        try:
            ff_dir.mkdir(parents=True, exist_ok=True)
            ff_file = ff_dir / f"{HOST_NAME}.json"
            ff_file.write_text(
                firefox_path.read_text(encoding="utf-8"), encoding="utf-8"
            )
            results["firefox"] = True
        except Exception:
            results["firefox"] = False

    return results


def unregister_all_browsers() -> dict[str, bool]:
    """Unregister PyIDM Native Messaging Host from all supported browsers."""
    results: dict[str, bool] = {}
    if sys.platform == "win32":
        for browser in WINDOWS_REGISTRY_PATHS:
            results[browser] = unregister_windows_registry(browser)
    else:
        for browser, path_str in LINUX_USER_PATHS.items():
            f = Path(os.path.expanduser(path_str)) / f"{HOST_NAME}.json"
            if f.exists():
                try:
                    f.unlink()
                    results[browser] = True
                except Exception:
                    results[browser] = False
            else:
                results[browser] = True
    return results


def get_registration_diagnostics() -> dict[str, BrowserRegistrationDetail]:
    """Return detailed registration and manifest validation status for every browser."""
    details: dict[str, BrowserRegistrationDetail] = {}
    if sys.platform == "win32":
        import winreg

        access = winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0)
        for browser, sub_key in WINDOWS_REGISTRY_PATHS.items():
            full_key = f"{sub_key}\\{HOST_NAME}"
            try:
                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER, full_key, 0, access
                ) as key:
                    val, _ = winreg.QueryValueEx(key, "")
            except FileNotFoundError:
                details[browser] = BrowserRegistrationDetail(
                    browser=browser,
                    registered=False,
                    manifest_path=None,
                    launcher_path=None,
                    issues=("Registry key not found",),
                )
                continue
            except Exception as ex:
                details[browser] = BrowserRegistrationDetail(
                    browser=browser,
                    registered=False,
                    manifest_path=None,
                    launcher_path=None,
                    issues=(f"Registry read error: {ex}",),
                )
                continue

            if not isinstance(val, str) or not val.strip():
                details[browser] = BrowserRegistrationDetail(
                    browser=browser,
                    registered=False,
                    manifest_path=None,
                    launcher_path=None,
                    issues=("Registry default value is empty",),
                )
                continue

            manifest_path = Path(val.strip())
            ok, issues = validate_manifest(manifest_path, browser)
            launcher_path: Path | None = None
            if manifest_path.is_file():
                try:
                    parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict) and isinstance(parsed.get("path"), str):
                        launcher_path = Path(parsed["path"])
                except Exception:
                    launcher_path = None
            details[browser] = BrowserRegistrationDetail(
                browser=browser,
                registered=ok,
                manifest_path=manifest_path,
                launcher_path=launcher_path,
                issues=issues,
            )
    else:
        for browser, path_str in LINUX_USER_PATHS.items():
            manifest_path = Path(os.path.expanduser(path_str)) / f"{HOST_NAME}.json"
            ok, issues = validate_manifest(manifest_path, browser)
            launcher_path = None
            if manifest_path.is_file():
                try:
                    parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict) and isinstance(parsed.get("path"), str):
                        launcher_path = Path(parsed["path"])
                except Exception:
                    launcher_path = None
            details[browser] = BrowserRegistrationDetail(
                browser=browser,
                registered=ok,
                manifest_path=manifest_path,
                launcher_path=launcher_path,
                issues=issues,
            )
    return details


def get_browser_status() -> dict[str, bool]:
    """Check whether Native Messaging registration is valid and active for each browser."""
    diagnostics = get_registration_diagnostics()
    return {browser: detail.registered for browser, detail in diagnostics.items()}
