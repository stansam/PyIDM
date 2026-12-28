"""Embedded FastAPI loopback server providing REST API for browser extensions."""

from __future__ import annotations

import asyncio
import secrets
import threading
import time

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request, Security
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import APIKeyHeader
from pydantic import BaseModel
from PySide6.QtCore import Qt

from app.application.browser_bridge import BrowserBridgeContext
from app.domain.downloads.services.category_classifier import CategoryClassifier
from app.domain.downloads.value_objects.headers import HttpHeaders
from app.domain.downloads.value_objects.url import DownloadUrl
from app.shared.constants import API_KEY_HEADER_NAME


class AddDownloadPayload(BaseModel):
    """Extended payload matching MediaDownloadRequest for full metadata preservation (S11)."""

    request_id: str | None = None
    url: str
    filename: str | None = None
    headers: dict[str, str] | None = None
    page_url: str | None = None
    size_str: str | None = None
    # S11: Rich metadata fields
    media_type: str | None = None
    resource_type: str | None = None
    width: int | None = None
    height: int | None = None
    bitrate: int | None = None
    codecs: str | None = None
    is_live: bool | None = None
    companion_audio_url: str | None = None
    variant: dict[str, object] | None = None
    quality: str | None = None
    container: str | None = None
    cookies: str | None = None


def create_browser_api_app(container: BrowserBridgeContext) -> FastAPI:
    """Create a secured FastAPI app for local browser extension communication."""
    app = FastAPI(title="PyIDM Local API", version="1.0.0")

    # Anti-CSRF: Restrict CORS strictly to extension origins
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^(chrome-extension|moz-extension)://.*$",
        allow_credentials=True,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )

    api_key_header = APIKeyHeader(name=API_KEY_HEADER_NAME, auto_error=False)

    async def verify_loopback_and_token(
        request: Request,
        token: str | None = Security(api_key_header),
    ) -> None:
        # Anti-DNS Rebinding: Ensure Host header matches allowed loopback host
        host = request.headers.get("host", "")
        expected_port = container.settings.api_port
        valid_hosts = (
            f"127.0.0.1:{expected_port}",
            f"localhost:{expected_port}",
        )
        if host not in valid_hosts:
            raise HTTPException(status_code=400, detail="Invalid Host header")

        if not token or not secrets.compare_digest(token, container.settings.api_secret_key):
            raise HTTPException(status_code=401, detail="Invalid API key")

    @app.get("/api/v1/health")
    async def health_check() -> dict[str, str]:
        return {"status": "ok", "app": "PyIDM"}

    _recent_requests: dict[str, tuple[float, dict[str, str]]] = {}
    _REQUEST_CACHE_TTL_SEC = 30.0

    @app.post("/api/v1/downloads", dependencies=[Depends(verify_loopback_and_token)])
    async def enqueue_download(payload: AddDownloadPayload) -> dict[str, str]:
        now = time.monotonic()
        if payload.request_id:
            expired = [k for k, (ts, _) in _recent_requests.items() if now - ts > _REQUEST_CACHE_TTL_SEC]
            for k in expired:
                _recent_requests.pop(k, None)
            cached = _recent_requests.get(payload.request_id)
            if cached is not None:
                return cached[1]
        try:
            url = DownloadUrl.parse(payload.url)
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        # S11: Prepare full metadata dict for the signal
        metadata = {
            "media_type": payload.media_type,
            "resource_type": payload.resource_type,
            "width": payload.width,
            "height": payload.height,
            "bitrate": payload.bitrate,
            "codecs": payload.codecs,
            "is_live": payload.is_live,
            "companion_audio_url": payload.companion_audio_url,
            "variant": payload.variant,
            "quality": payload.quality,
            "container": payload.container,
            "cookies": payload.cookies,
        }

        if container.settings.show_browser_download_dialog:
            # S14: Synchronous wait for dialog result using thread-safe loop wakeup
            loop = asyncio.get_running_loop()
            result_event = asyncio.Event()
            result_container: dict[str, object] = {
                "status": None,
                "download_id": None,
                "final_url": None,
                "final_filename": None,
                "final_dir": None,
                "final_connections": None,
            }

            def on_dialog_result(
                status: str,
                download_id: str = "",
                final_url: str = "",
                final_filename: str = "",
                final_dir: str = "",
                final_connections: int = 0,
            ) -> None:
                result_container.update(
                    {
                        "status": status,
                        "download_id": download_id,
                        "final_url": final_url,
                        "final_filename": final_filename,
                        "final_dir": final_dir,
                        "final_connections": final_connections,
                    }
                )
                loop.call_soon_threadsafe(result_event.set)

            # Connect one-shot handler with DirectConnection so thread-safe loop wakeup runs immediately
            handler_id = container.signal_emitter.browser_download_confirmed.connect(
                on_dialog_result,
                Qt.ConnectionType.DirectConnection,
            )

            # Emit extended signal with metadata
            container.signal_emitter.browser_download_requested.emit(
                payload.url,
                payload.filename or "",
                payload.page_url or "",
                payload.size_str or "",
                container.settings.default_connections,
                metadata,
            )

            try:
                # Wait for dialog with timeout
                await asyncio.wait_for(result_event.wait(), timeout=60.0)
            except TimeoutError as err:
                raise HTTPException(status_code=408, detail="Dialog timeout") from err
            finally:
                container.signal_emitter.browser_download_confirmed.disconnect(handler_id)

            if result_container["status"] == "accepted":
                download_id_val = result_container["download_id"]
                final_filename_val = result_container["final_filename"]
                resp = {
                    "status": "prompted",
                    "url": payload.url,
                    "download_id": str(download_id_val) if download_id_val else "",
                    "filename": str(final_filename_val)
                    if final_filename_val
                    else (payload.filename or ""),
                }
                if payload.request_id:
                    _recent_requests[payload.request_id] = (time.monotonic(), resp)
                return resp
            return {"status": "cancelled", "url": payload.url}

        custom_h = HttpHeaders(payload.headers) if payload.headers else HttpHeaders()
        if payload.page_url and not custom_h.get("referer"):
            custom_h = custom_h.with_header("Referer", payload.page_url)
        # S15: Add cookies from payload
        if payload.cookies and not custom_h.get("cookie"):
            custom_h = custom_h.with_header("Cookie", payload.cookies)

        # ARCH-04: go through the shared registration service so this path
        # carries the same rich metadata and queue-manager registration as
        # the dialog-confirmed path above, instead of dropping it.
        download = container.download_registration_service.register(
            url,
            payload.filename,
            container.settings.download_dir,
            connection_count=container.settings.default_connections,
            custom_headers=custom_h,
            category=CategoryClassifier.classify(payload.media_type, payload.filename or ""),
            media_type=payload.media_type,
            variant=payload.variant,
            companion_audio_url=payload.companion_audio_url,
            is_live=bool(payload.is_live),
            codecs=payload.codecs,
            interactive_duplicate_check=False,
        )
        container.signal_emitter.download_added.emit(str(download.id))

        resp = {"status": "enqueued", "download_id": str(download.id), "filename": download.filename}
        if payload.request_id:
            # BRIDGE-02: populate the idempotency cache here too, matching the
            # dialog-required branch above, so a retried request on this path
            # also gets deduplicated instead of silently creating a duplicate.
            _recent_requests[payload.request_id] = (time.monotonic(), resp)
        return resp

    return app


class LocalApiServer:
    """Wrapper managing the background uvicorn/FastAPI server thread."""

    def __init__(self, container: BrowserBridgeContext) -> None:
        self.container = container
        self.app = create_browser_api_app(container)
        self.server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        config = uvicorn.Config(
            app=self.app,
            host=self.container.settings.api_host,
            port=self.container.settings.api_port,
            log_level="warning",
            loop="asyncio",
        )
        self.server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self.server.run, daemon=True, name="PyIDM-LocalAPI")
        self._thread.start()

    def stop(self) -> None:
        if self.server:
            self.server.should_exit = True
