"""Integration tests for the local FastAPI browser extension loopback API."""

from __future__ import annotations

import threading
from pathlib import Path

import httpx
import pytest

from app.application.container import Container
from app.infrastructure.browser.server import create_browser_api_app
from app.infrastructure.configuration.app_settings import AppSettings
from app.shared.constants import API_KEY_HEADER_NAME


@pytest.mark.asyncio
async def test_browser_api_health_and_enqueue(tmp_path: Path) -> None:
    settings = AppSettings(
        download_dir=tmp_path / "downloads",
        temp_dir=tmp_path / "temp",
        db_path=tmp_path / "api_test.db",
        api_port=8743,
        api_secret_key="secret-token-test",
    )
    container = Container(settings)
    app = create_browser_api_app(container)

    # Simulate cross-thread Qt MainWindow confirmation dialog handler
    next_dialog_action = "accepted"

    def handle_prompt(
        url: str,
        filename: str,
        _page_url: str,
        _size_str: str,
        _conns: int,
        _metadata: dict[str, object],
    ) -> None:
        def _emit_from_worker() -> None:
            if next_dialog_action == "accepted":
                container.signal_emitter.browser_download_confirmed.emit(
                    "accepted", "dl-prompt-1", url, filename, str(tmp_path / "downloads"), 4
                )
            else:
                container.signal_emitter.browser_download_confirmed.emit(
                    "cancelled", "", "", "", "", 0
                )

        threading.Thread(target=_emit_from_worker, daemon=True).start()

    conn = container.signal_emitter.browser_download_requested.connect(handle_prompt)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8743"
        ) as client:
            # 1. Health endpoint
            health_resp = await client.get("/api/v1/health")
            assert health_resp.status_code == 200
            assert health_resp.json() == {"status": "ok", "app": "PyIDM"}

            # 2. Unauthorized request (missing token)
            unauth_resp = await client.post(
                "/api/v1/downloads",
                json={"url": "https://example.com/file.zip"},
                headers={"Host": "127.0.0.1:8743"},
            )
            assert unauth_resp.status_code == 401

            # 3. DNS Rebinding simulation (invalid host header)
            bad_host_resp = await client.post(
                "/api/v1/downloads",
                json={"url": "https://example.com/file.zip"},
                headers={
                    "Host": "malicious-site.com",
                    API_KEY_HEADER_NAME: "secret-token-test",
                },
            )
            assert bad_host_resp.status_code == 400

            # 4. Valid Prompt request accepted via cross-thread dialog confirmation
            next_dialog_action = "accepted"
            valid_resp = await client.post(
                "/api/v1/downloads",
                json={"url": "https://example.com/file.zip", "filename": "downloaded.zip"},
                headers={
                    "Host": "127.0.0.1:8743",
                    API_KEY_HEADER_NAME: "secret-token-test",
                },
            )
            assert valid_resp.status_code == 200
            data = valid_resp.json()
            assert data["status"] == "prompted"
            assert data["download_id"] == "dl-prompt-1"

            # 5. Valid Prompt request cancelled by user
            next_dialog_action = "cancelled"
            cancel_resp = await client.post(
                "/api/v1/downloads",
                json={"url": "https://example.com/file.zip", "filename": "downloaded.zip"},
                headers={
                    "Host": "127.0.0.1:8743",
                    API_KEY_HEADER_NAME: "secret-token-test",
                },
            )
            assert cancel_resp.status_code == 200
            assert cancel_resp.json()["status"] == "cancelled"

            # 6. When confirmation dialog is disabled, it directly enqueues
            settings.show_browser_download_dialog = False
            direct_resp = await client.post(
                "/api/v1/downloads",
                json={"url": "https://example.com/file2.zip", "filename": "direct.zip"},
                headers={
                    "Host": "127.0.0.1:8743",
                    API_KEY_HEADER_NAME: "secret-token-test",
                },
            )
            assert direct_resp.status_code == 200
            direct_data = direct_resp.json()
            assert direct_data["status"] == "enqueued"
            assert "download_id" in direct_data
    finally:
        container.signal_emitter.browser_download_requested.disconnect(conn)

    all_dl = container.download_repo.get_all()
    assert len(all_dl) == 1
    assert all_dl[0].filename == "direct.zip"


@pytest.mark.asyncio
async def test_browser_api_auto_accept_carries_metadata_and_dedupes_retries(
    tmp_path: Path,
) -> None:
    """ARCH-04: the auto-accept branch must build the same rich Download as
    the dialog-confirmed path instead of dropping category/media metadata.
    BRIDGE-02: a retried request_id on this branch must be deduplicated too,
    not just on the dialog-required branch."""
    settings = AppSettings(
        download_dir=tmp_path / "downloads",
        temp_dir=tmp_path / "temp",
        db_path=tmp_path / "api_test2.db",
        api_port=8744,
        api_secret_key="secret-token-test",
        show_browser_download_dialog=False,
    )
    container = Container(settings)
    app = create_browser_api_app(container)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8744") as client:
        payload = {
            "request_id": "retry-req-1",
            "url": "https://example.com/video/stream.m3u8",
            "filename": "episode.mp4",
            "media_type": "video/mp4",
            "codecs": "avc1",
            "is_live": True,
            "companion_audio_url": "https://example.com/audio.m4a",
            "variant": {"id": "720p"},
        }
        headers = {"Host": "127.0.0.1:8744", API_KEY_HEADER_NAME: "secret-token-test"}

        first = await client.post("/api/v1/downloads", json=payload, headers=headers)
        assert first.status_code == 200
        first_data = first.json()
        assert first_data["status"] == "enqueued"

        retry = await client.post("/api/v1/downloads", json=payload, headers=headers)
        assert retry.status_code == 200
        assert retry.json() == first_data

    all_dl = container.download_repo.get_all()
    assert len(all_dl) == 1  # the retried request_id must not create a second download
    # category is the one piece of this metadata the SQL mapper persists (the
    # rest, like media_type/variant/is_live, are domain-entity-only fields not
    # written to the DB at all, by existing precedent — see STORE-05's
    # expected_checksum/checksum_algo — so they aren't asserted after reload
    # here; DownloadRegistrationService's own tests cover them being set on
    # the freshly-constructed entity before any persistence round trip).
    assert all_dl[0].category.name == "VIDEOS"
