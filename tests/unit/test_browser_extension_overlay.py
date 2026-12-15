"""Verification tests for browser extension bundles, manifests, and JS suite."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

EXT_ROOT = Path(__file__).resolve().parents[2] / "browser_extensions"
JS_TEST_FILE = Path(__file__).resolve().parent / "extension_overlay.test.mjs"


def test_extension_manifests_and_bundles_sync() -> None:
    """Verify Chromium & Firefox manifests and bundled targets match modular build output."""
    for target in (
        EXT_ROOT / "dist" / "chromium",
        EXT_ROOT / "dist" / "firefox",
        EXT_ROOT / "chrome",
    ):
        assert (target / "manifest.json").exists()
        assert (target / "background.js").exists()
        assert (target / "content.js").exists()
        assert (target / "page_bridge.js").exists()
        assert not (target / "overlay.js").exists()
        assert not (target / "overlay.css").exists()

        manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
        assert "nativeMessaging" in manifest["permissions"]

        content_scripts = manifest["content_scripts"]
        assert len(content_scripts) == 2
        assert content_scripts[0]["all_frames"] is True
        assert content_scripts[0]["js"] == ["page_bridge.js"]
        assert content_scripts[0]["world"] == "MAIN"
        assert content_scripts[1]["all_frames"] is True
        assert content_scripts[1]["js"] == ["content.js"]

        if target.name == "firefox":
            assert manifest["browser_specific_settings"]["gecko"]["id"] == "pyidm@pyidm.local"
        else:
            assert isinstance(manifest.get("key"), str) and len(manifest["key"]) > 100

    assert not (EXT_ROOT / "src" / "content" / "overlay.css").exists()


def test_browser_overlay_javascript_suite() -> None:
    """Run Node.js unit & DOM-simulation tests for extension content and background scripts."""
    node_exe = shutil.which("node")
    if node_exe is None:
        pytest.skip("Node.js runtime not installed")

    result = subprocess.run(
        [node_exe, "--test", str(JS_TEST_FILE)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"Node test failure:\n{result.stdout}\n{result.stderr}"
