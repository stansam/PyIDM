"""Unit and subprocess protocol tests for Native Messaging Host."""

from __future__ import annotations

import io
import json
import os
import struct
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from app.application.container import Container
from app.infrastructure.browser.native_host import NativeMessagingHost
from app.infrastructure.browser.registration import create_host_manifests
from app.infrastructure.configuration.app_settings import AppSettings


def _frame_message(payload: Mapping[str, object]) -> bytes:
    encoded = json.dumps(payload).encode("utf-8")
    return struct.pack("@I", len(encoded)) + encoded


def _frame_raw(raw_bytes: bytes) -> bytes:
    return struct.pack("@I", len(raw_bytes)) + raw_bytes


def _unframe_message(raw_bytes: bytes) -> tuple[dict[str, object], bytes]:
    length = int(struct.unpack("@I", raw_bytes[:4])[0])
    payload = json.loads(raw_bytes[4 : 4 + length].decode("utf-8"))
    remaining = raw_bytes[4 + length :]
    return payload, remaining


def _make_container(tmp_path: Path) -> Container:
    settings = AppSettings(
        download_dir=tmp_path / "downloads",
        temp_dir=tmp_path / "temp",
        db_path=tmp_path / "test.db",
        api_port=59991,  # unused port so ConnectError triggers immediately in standalone tests
    )
    return Container(settings)


def test_native_host_read_write_multiple_requests(tmp_path: Path) -> None:
    container = _make_container(tmp_path)

    msg1 = {"type": "PING", "request_id": "1"}
    msg2 = {"type": "GET_STATUS", "request_id": "2"}
    in_buffer = io.BytesIO(_frame_message(msg1) + _frame_message(msg2))
    out_buffer = io.BytesIO()

    host = NativeMessagingHost(container, in_stream=in_buffer, out_stream=out_buffer)
    host.run_loop()

    out_bytes = out_buffer.getvalue()
    out1, rem1 = _unframe_message(out_bytes)
    assert out1["type"] == "STATUS_RESPONSE"
    assert out1["request_id"] == "1"

    out2, rem2 = _unframe_message(rem1)
    assert out2["type"] == "STATUS_RESPONSE"
    assert out2["request_id"] == "2"
    assert out2["app"] == "PyIDM"
    assert rem2 == b""


def test_native_host_piggybacks_loopback_credentials_on_every_response(
    tmp_path: Path,
) -> None:
    """EXT-01: the extension has no other channel to learn the loopback REST
    API's port/secret (a random, rotatable value persisted only in the
    desktop app's own settings file), so it must ride along on every native
    messaging response for the extension to be able to cache it and later
    fall back to the REST API directly if the native channel itself breaks."""
    container = _make_container(tmp_path)

    in_buffer = io.BytesIO(
        _frame_message({"type": "PING", "request_id": "1"})
        + _frame_message({"type": "UNKNOWN_TYPE", "request_id": "2"})
    )
    out_buffer = io.BytesIO()

    host = NativeMessagingHost(container, in_stream=in_buffer, out_stream=out_buffer)
    host.run_loop()

    out_bytes = out_buffer.getvalue()
    out1, rem1 = _unframe_message(out_bytes)
    out2, rem2 = _unframe_message(rem1)

    for out in (out1, out2):
        assert out["loopback_api_port"] == container.settings.api_port
        assert out["loopback_api_key"] == container.settings.api_secret_key
    assert rem2 == b""


def test_native_host_malformed_framing_and_invalid_json(tmp_path: Path) -> None:
    container = _make_container(tmp_path)

    # Valid frame with invalid JSON, followed by valid PING
    in_buffer = io.BytesIO(
        _frame_raw(b"{not-valid-json") + _frame_message({"type": "PING", "request_id": "after-err"})
    )
    out_buffer = io.BytesIO()
    host = NativeMessagingHost(container, in_stream=in_buffer, out_stream=out_buffer)
    host.run_loop()

    out1, rem1 = _unframe_message(out_buffer.getvalue())
    assert out1["type"] == "ERROR"
    assert out1["error_code"] == "INVALID_JSON"

    out2, _ = _unframe_message(rem1)
    assert out2["type"] == "STATUS_RESPONSE"
    assert out2["request_id"] == "after-err"

    # Truncated header -> returns None cleanly
    trunc_host = NativeMessagingHost(
        container, in_stream=io.BytesIO(b"\x04\x00"), out_stream=io.BytesIO()
    )
    assert trunc_host.read_message() is None

    # Zero-length frame -> returns None cleanly
    zero_host = NativeMessagingHost(
        container, in_stream=io.BytesIO(struct.pack("@I", 0)), out_stream=io.BytesIO()
    )
    assert zero_host.read_message() is None

    # Truncated payload -> returns None cleanly
    short_host = NativeMessagingHost(
        container,
        in_stream=io.BytesIO(struct.pack("@I", 100) + b"short"),
        out_stream=io.BytesIO(),
    )
    assert short_host.read_message() is None


def test_native_host_unsupported_and_missing_fields(tmp_path: Path) -> None:
    container = _make_container(tmp_path)
    host = NativeMessagingHost(container, in_stream=io.BytesIO(), out_stream=io.BytesIO())

    unsupported = host.handle_message({"type": "BOGUS_ACTION", "request_id": "r-1"})
    assert unsupported["type"] == "ERROR"
    assert unsupported["error_code"] == "UNSUPPORTED_MESSAGE_TYPE"

    missing_url = host.handle_message({"type": "ENQUEUE_MEDIA_DOWNLOAD", "request_id": "r-2"})
    assert missing_url["type"] == "DOWNLOAD_REJECTED"
    assert missing_url["error_code"] == "MISSING_URL"

    invalid_url = host.handle_message(
        {"type": "ENQUEUE_MEDIA_DOWNLOAD", "request_id": "r-3", "url": "not-a-valid-url"}
    )
    assert invalid_url["type"] == "DOWNLOAD_REJECTED"
    assert invalid_url["error_code"] == "INVALID_URL"


def test_native_host_enqueue_media_standalone_and_null_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    container = _make_container(tmp_path)
    # CONF-02: the standalone fallback only proceeds without a GUI to confirm
    # with when settings don't require that confirmation dialog in the first
    # place; see test_native_host_standalone_rejects_when_dialog_required below
    # for the (now default) case where it does.
    container.settings.show_browser_download_dialog = False
    monkeypatch.setattr(
        container.download_manager,
        "start_download",
        lambda _id: True,  # pyrefly: ignore[implicit-any-lambda]
    )

    host = NativeMessagingHost(container, in_stream=io.BytesIO(), out_stream=io.BytesIO())

    enqueue_msg: dict[str, object] = {
        "type": "ENQUEUE_MEDIA_DOWNLOAD",
        "request_id": "req-101",
        "url": "https://example.com/video/sample.mp4",
        "title": "My Vacation Video",
        "container": None,
        "page_url": "https://example.com/watch",
        "headers": {"User-Agent": "Mozilla/5.0 Test"},
    }

    resp = host.handle_message(enqueue_msg)
    assert resp["type"] == "DOWNLOAD_ACCEPTED"
    assert resp["request_id"] == "req-101"
    assert resp["status"] == "enqueued"
    assert resp["filename"] == "My Vacation Video"
    assert "None" not in str(resp["filename"])

    downloads = container.download_repo.get_all()
    assert len(downloads) == 1
    assert downloads[0].url.raw == "https://example.com/video/sample.mp4"
    assert downloads[0].custom_headers.get("referer") == "https://example.com/watch"


def test_native_host_standalone_rejects_when_dialog_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CONF-02: with no desktop GUI reachable to show the confirmation dialog
    settings require, the standalone fallback must reject rather than silently
    auto-accepting as if the dialog had been shown and approved."""
    container = _make_container(tmp_path)
    assert container.settings.show_browser_download_dialog is True
    monkeypatch.setattr(
        container.download_manager,
        "start_download",
        lambda _id: True,  # pyrefly: ignore[implicit-any-lambda]
    )

    host = NativeMessagingHost(container, in_stream=io.BytesIO(), out_stream=io.BytesIO())

    enqueue_msg: dict[str, object] = {
        "type": "ENQUEUE_MEDIA_DOWNLOAD",
        "request_id": "req-102",
        "url": "https://example.com/video/sample.mp4",
        "title": "My Vacation Video",
    }

    resp = host.handle_message(enqueue_msg)
    assert resp["type"] == "DOWNLOAD_REJECTED"
    assert resp["request_id"] == "req-102"
    assert resp["error_code"] == "DESKTOP_NOT_RUNNING"

    assert container.download_repo.get_all() == []


def test_native_host_forwards_to_running_desktop_and_respects_cancel_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    container = _make_container(tmp_path)
    host = NativeMessagingHost(container, in_stream=io.BytesIO(), out_stream=io.BytesIO())

    # 1. Desktop accepts via dialog (prompted)
    mock_client = MagicMock()
    mock_client.post.return_value = httpx.Response(
        200,
        json={"status": "prompted", "download_id": "dl-123", "filename": "Chosen.mp4"},
    )
    monkeypatch.setattr(container.http_client, "_client", mock_client)

    accepted = host.handle_message(
        {
            "type": "ENQUEUE_MEDIA_DOWNLOAD",
            "request_id": "r-accept",
            "url": "https://example.com/clip.mp4",
            "title": "Clip",
            "container": "mp4",
            "size_str": "12.5 MB",
        }
    )
    assert accepted["type"] == "DOWNLOAD_ACCEPTED"
    assert accepted["status"] == "prompted"
    assert accepted["download_id"] == "dl-123"
    assert accepted["filename"] == "Chosen.mp4"
    # Verify size_str wasn't overwritten by empty quality
    posted_json = mock_client.post.call_args.kwargs["json"]
    assert posted_json["size_str"] == "12.5 MB"
    assert len(container.download_repo.get_all()) == 0

    # 2. Desktop user cancels dialog -> MUST return DOWNLOAD_REJECTED, no duplicate download
    mock_client.post.return_value = httpx.Response(
        200, json={"status": "cancelled", "url": "https://example.com/clip.mp4"}
    )
    cancelled = host.handle_message(
        {
            "type": "ENQUEUE_MEDIA_DOWNLOAD",
            "request_id": "r-cancel",
            "url": "https://example.com/clip.mp4",
        }
    )
    assert cancelled["type"] == "DOWNLOAD_REJECTED"
    assert cancelled["error_code"] == "REQUEST_CANCELLED"
    assert len(container.download_repo.get_all()) == 0

    # 3. Desktop returns 401 -> MUST NOT fall back to standalone download
    mock_client.post.return_value = httpx.Response(401, json={"detail": "Invalid API key"})
    unauth = host.handle_message(
        {
            "type": "ENQUEUE_MEDIA_DOWNLOAD",
            "request_id": "r-401",
            "url": "https://example.com/clip.mp4",
        }
    )
    assert unauth["type"] == "DOWNLOAD_REJECTED"
    assert unauth["error_code"] == "AUTH_FAILED"
    assert len(container.download_repo.get_all()) == 0


def test_native_host_subprocess_launcher_from_outside_repo_no_stdout_contamination(
    tmp_path: Path,
) -> None:
    """Spawn the generated launcher from a temp directory with spaces and verify binary stdio framing."""
    manifest_dir = tmp_path / "host dir with spaces"
    chromium_manifest, _ = create_host_manifests(
        manifest_dir=manifest_dir,
        python_exe=Path(sys.executable),
        include_discovered=False,
    )
    manifest_data = json.loads(chromium_manifest.read_text(encoding="utf-8"))
    launcher = Path(manifest_data["path"])
    assert launcher.is_file()

    env = os.environ.copy()
    env["PYIDM_DB_PATH"] = str(tmp_path / "subproc.db")
    env["PYIDM_DOWNLOAD_DIR"] = str(tmp_path / "dl")
    env["PYIDM_TEMP_DIR"] = str(tmp_path / "tmp")
    env["PYIDM_API_PORT"] = "59992"

    cmd = ["cmd.exe", "/c", str(launcher)] if sys.platform == "win32" else [str(launcher)]
    input_bytes = _frame_message({"type": "PING", "request_id": "sub-1"})

    proc = subprocess.run(
        cmd,
        cwd=str(manifest_dir),  # Deliberately NOT repo root
        input=input_bytes,
        capture_output=True,
        env=env,
        timeout=20,
        check=False,
    )

    assert proc.returncode == 0, f"Launcher failed: stderr={proc.stderr!r}"
    assert len(proc.stdout) >= 4
    resp, trailing = _unframe_message(proc.stdout)
    assert trailing == b""
    assert resp["type"] == "STATUS_RESPONSE"
    assert resp["request_id"] == "sub-1"
    assert resp["app"] == "PyIDM"
