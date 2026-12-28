"""Native Messaging stdio host communication layer for WebExtensions."""

from __future__ import annotations

import json
import logging
import os
import struct
import sys
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import IO

import httpx

from app.application.browser_bridge import BrowserBridgeContext
from app.domain.downloads.services.category_classifier import CategoryClassifier
from app.domain.downloads.services.filename_resolver import FilenameResolver
from app.domain.downloads.value_objects.headers import HttpHeaders
from app.domain.downloads.value_objects.url import DownloadUrl
from app.engine.media.manifest_parser import ManifestParser
from app.engine.media.models import MediaVariant

logger = logging.getLogger("PyIDM.NativeHost")

MAX_INCOMING_MESSAGE_BYTES = 64 * 1024 * 1024  # 64 MiB guard
MAX_OUTGOING_MESSAGE_BYTES = 1024 * 1024  # Chrome enforces 1 MiB host -> extension limit

# Set binary mode on Windows to prevent \n <-> \r\n translation from corrupting length headers
if sys.platform == "win32":
    import msvcrt

    try:
        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
    except Exception:
        pass


def _read_exact(stream: IO[bytes], size: int) -> bytes:
    """Read exactly `size` bytes unless EOF is reached."""
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _optional_str(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _optional_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


class NativeMessagingHost:
    """Implements WebExtensions Native Messaging standard protocol over stdin/stdout."""

    def __init__(
        self,
        container: BrowserBridgeContext,
        in_stream: IO[bytes] | None = None,
        out_stream: IO[bytes] | None = None,
    ) -> None:
        self.container = container
        self.in_stream: IO[bytes] = in_stream or sys.stdin.buffer
        self.out_stream: IO[bytes] = out_stream or sys.stdout.buffer
        self._write_lock = threading.Lock()
        self._stop_event = threading.Event()

    def stop(self) -> None:
        """Signal the native messaging read loop to stop gracefully."""
        self._stop_event.set()

    def read_message(self) -> dict[str, object] | None:
        """Read a single length-prefixed JSON message from the input stream."""
        raw_length = _read_exact(self.in_stream, 4)
        if not raw_length:
            return None  # Clean EOF
        if len(raw_length) < 4:
            logger.warning("Truncated native message length header (%d bytes)", len(raw_length))
            return None

        message_length = int(struct.unpack("@I", raw_length)[0])
        if message_length == 0 or message_length > MAX_INCOMING_MESSAGE_BYTES:
            logger.warning("Invalid native messaging payload length: %d", message_length)
            return None

        raw_payload = _read_exact(self.in_stream, message_length)
        if len(raw_payload) < message_length:
            logger.warning(
                "Truncated native message payload: expected %d bytes, got %d",
                message_length,
                len(raw_payload),
            )
            return None

        try:
            decoded = raw_payload.decode("utf-8")
        except UnicodeDecodeError as ex:
            logger.error("Failed to decode native message UTF-8: %s", ex)
            return {
                "type": "__PROTOCOL_ERROR__",
                "error_code": "INVALID_UTF8",
                "error": f"Invalid UTF-8 in native message: {ex}",
            }

        try:
            parsed: object = json.loads(decoded)
        except Exception as ex:
            logger.error("Failed to parse native message JSON: %s", ex)
            return {
                "type": "__PROTOCOL_ERROR__",
                "error_code": "INVALID_JSON",
                "error": f"Invalid JSON in native message: {ex}",
            }

        if not isinstance(parsed, dict):
            logger.warning(
                "Native message root must be a JSON object, got %s", type(parsed).__name__
            )
            return {
                "type": "__PROTOCOL_ERROR__",
                "error_code": "INVALID_MESSAGE",
                "error": "Native message must be a JSON object",
            }

        return {str(k): v for k, v in parsed.items()}

    def send_message(self, message: Mapping[str, object]) -> bool:
        """Send a length-prefixed UTF-8 JSON message to the output stream."""
        try:
            encoded = json.dumps(message, separators=(",", ":")).encode("utf-8")
            if len(encoded) > MAX_OUTGOING_MESSAGE_BYTES:
                logger.error(
                    "Outgoing native message exceeds 1 MiB limit (%d bytes)",
                    len(encoded),
                )
                fallback = {
                    "type": "ERROR",
                    "request_id": message.get("request_id"),
                    "error_code": "RESPONSE_TOO_LARGE",
                    "error": "Response payload exceeded native messaging 1 MiB limit",
                }
                encoded = json.dumps(fallback, separators=(",", ":")).encode("utf-8")

            length_prefix = struct.pack("@I", len(encoded))
            with self._write_lock:
                self.out_stream.write(length_prefix + encoded)
                self.out_stream.flush()
            return True
        except Exception as ex:
            logger.error("Failed to write native message: %s", ex)
            return False

    def _is_desktop_api_running(self) -> bool:
        api_port = self.container.settings.api_port
        health_url = f"http://127.0.0.1:{api_port}/api/v1/health"
        try:
            resp = self.container.http_client._client.get(health_url, timeout=0.5)
            return resp.status_code == 200
        except Exception:
            return False

    def handle_message(self, message: Mapping[str, object]) -> dict[str, object]:
        """Dispatch a single parsed native message to the appropriate handler."""
        msg_type = str(message.get("type", "")).upper()
        request_id = message.get("request_id")

        if msg_type == "__PROTOCOL_ERROR__":
            return {
                "type": "ERROR",
                "request_id": request_id,
                "error_code": str(message.get("error_code", "INVALID_MESSAGE")),
                "error": str(message.get("error", "Malformed native message")),
            }

        if msg_type in ("GET_STATUS", "PING"):
            return {
                "type": "STATUS_RESPONSE",
                "request_id": request_id,
                "status": "ready",
                "app": "PyIDM",
                "version": "0.1.0",
                "desktop_running": self._is_desktop_api_running(),
                "active_downloads": self.container.download_manager.get_active_count(),
            }

        if msg_type in ("ENQUEUE_MEDIA_DOWNLOAD", "ENQUEUE_DOWNLOAD", "DOWNLOAD_REQUEST"):
            return self._handle_enqueue(message)

        if msg_type == "PARSE_MANIFEST":
            return self._handle_parse_manifest(message)

        return {
            "type": "ERROR",
            "request_id": request_id,
            "error_code": "UNSUPPORTED_MESSAGE_TYPE",
            "error": f"Unknown message type: {msg_type}",
        }

    def _resolve_requested_filename(
        self,
        message: Mapping[str, object],
        container_ext: str | None,
        url: DownloadUrl,
    ) -> str:
        explicit_filename = _optional_str(message.get("filename"))
        suggested_title = _optional_str(message.get("title"))

        candidate_name: str | None = explicit_filename
        if candidate_name is None and suggested_title is not None:
            if container_ext and not suggested_title.lower().endswith(f".{container_ext.lower()}"):
                candidate_name = f"{suggested_title}.{container_ext}"
            else:
                candidate_name = suggested_title

        existing_names = {d.filename for d in self.container.download_repo.get_all()}
        resolved = FilenameResolver.resolve(candidate_name, url, existing_names)
        if container_ext and not Path(resolved).suffix:
            resolved = f"{resolved}.{container_ext}"
        return resolved

    def _handle_enqueue(self, message: Mapping[str, object]) -> dict[str, object]:
        request_id = message.get("request_id")
        raw_url = _optional_str(message.get("url")) or ""

        if not raw_url:
            return {
                "type": "DOWNLOAD_REJECTED",
                "request_id": request_id,
                "error_code": "MISSING_URL",
                "reason": "Missing URL parameter",
            }

        try:
            url = DownloadUrl.parse(raw_url)
        except Exception as ex:
            return {
                "type": "DOWNLOAD_REJECTED",
                "request_id": request_id,
                "error_code": "INVALID_URL",
                "reason": f"Invalid URL: {ex}",
            }

        # S11: Parse rich metadata from message safely (preserving None when null in JSON)
        media_type = _optional_str(message.get("media_type")) or "PROGRESSIVE"
        resource_type = _optional_str(message.get("resource_type"))
        width = _optional_int(message.get("width"))
        height = _optional_int(message.get("height"))
        bitrate = _optional_int(message.get("bitrate"))
        codecs = _optional_str(message.get("codecs"))
        is_live = bool(message.get("is_live", False))
        companion_audio_url = _optional_str(message.get("companion_audio_url"))
        raw_variant = message.get("variant")
        variant: dict[str, object] | None = (
            {str(k): v for k, v in raw_variant.items()}
            if isinstance(raw_variant, Mapping)
            else None
        )
        quality = _optional_str(message.get("quality"))
        raw_container = _optional_str(message.get("container"))
        container_ext = raw_container.lstrip(".") if raw_container else None
        if container_ext == "":
            container_ext = None
        referrer = _optional_str(message.get("referrer"))
        size_str = _optional_str(message.get("size_str")) or quality or ""

        # Parse request headers
        raw_headers = message.get("headers")
        custom_headers = (
            HttpHeaders({str(k): str(v) for k, v in raw_headers.items()})
            if isinstance(raw_headers, Mapping)
            else HttpHeaders()
        )

        # Cookie header handling
        cookies = _optional_str(message.get("cookies"))
        if cookies and not custom_headers.get("cookie"):
            custom_headers = custom_headers.with_header("Cookie", cookies)

        # Referer header handling
        page_url = _optional_str(message.get("page_url"))
        if page_url and not custom_headers.get("referer"):
            custom_headers = custom_headers.with_header("Referer", page_url)
        if referrer and not custom_headers.get("referer"):
            custom_headers = custom_headers.with_header("Referer", referrer)

        filename = self._resolve_requested_filename(message, container_ext, url)

        # 1. Forward to running PyIDM desktop GUI if active
        api_port = self.container.settings.api_port
        api_url = f"http://127.0.0.1:{api_port}/api/v1/downloads"
        secret = self.container.settings.api_secret_key

        forward_payload: dict[str, object] = {
            "request_id": _optional_str(message.get("request_id")),
            "url": url.raw,
            "filename": filename,
            "headers": custom_headers.to_dict(),
            "page_url": page_url,
            "size_str": size_str,
            "media_type": media_type,
            "resource_type": resource_type,
            "width": width,
            "height": height,
            "bitrate": bitrate,
            "codecs": codecs,
            "is_live": is_live,
            "companion_audio_url": companion_audio_url,
            "variant": variant,
            "quality": quality,
            "container": container_ext,
            "cookies": cookies,
        }

        try:
            # Windows loopback TCP refusal takes ~2.1s; 2.5s connect distinguishes closed vs slow GUI.
            ipc_timeout = httpx.Timeout(connect=2.5, read=65.0, write=5.0, pool=5.0)
            resp = self.container.http_client._client.post(
                api_url,
                json=forward_payload,
                headers={"X-PyIDM-Key": secret, "Host": f"127.0.0.1:{api_port}"},
                timeout=ipc_timeout,
            )
            return self._translate_desktop_response(resp, request_id, filename)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            # Desktop GUI API is not listening on loopback; proceed to standalone fallback.
            logger.info(
                "Desktop GUI API not reachable on port %d; using standalone enqueue", api_port
            )
        except httpx.ReadTimeout:
            return {
                "type": "DOWNLOAD_REJECTED",
                "request_id": request_id,
                "error_code": "DESKTOP_TIMEOUT",
                "reason": "PyIDM desktop confirmation timed out.",
            }
        except httpx.HTTPError as ex:
            logger.warning("Desktop API communication error: %s", ex)
            return {
                "type": "DOWNLOAD_REJECTED",
                "request_id": request_id,
                "error_code": "IPC_ERROR",
                "reason": f"Failed to communicate with PyIDM desktop app: {ex}",
            }

        # 2. Standalone fallback if desktop GUI is not running.
        # CONF-02: if the user's settings require a confirmation dialog, there is
        # no GUI reachable to show it to them here — reject rather than silently
        # auto-accepting, instead of proceeding as if the dialog had been shown.
        if self.container.settings.show_browser_download_dialog:
            return {
                "type": "DOWNLOAD_REJECTED",
                "request_id": request_id,
                "error_code": "DESKTOP_NOT_RUNNING",
                "reason": (
                    "PyIDM desktop app is not running and your settings require "
                    "confirming downloads, so this request cannot be accepted "
                    "without it. Start PyIDM and try again."
                ),
            }

        # ARCH-04: go through the shared registration service so this path
        # carries the same metadata/queue-registration steps as the other
        # entry points instead of hand-rolling them again. `filename` is
        # already resolved above (via `_resolve_requested_filename`), so skip
        # resolving it a second time.
        download = self.container.download_registration_service.register(
            url,
            filename,
            self.container.settings.download_dir,
            connection_count=self.container.settings.default_connections,
            custom_headers=custom_headers,
            category=CategoryClassifier.classify(media_type, filename),
            media_type=media_type,
            variant=variant,
            companion_audio_url=companion_audio_url,
            is_live=is_live,
            codecs=codecs,
            resolve_filename=False,
            interactive_duplicate_check=False,
        )

        return {
            "type": "DOWNLOAD_ACCEPTED",
            "request_id": request_id,
            "download_id": str(download.id),
            "filename": filename,
            "status": "enqueued",
        }

    @staticmethod
    def _translate_desktop_response(
        resp: httpx.Response,
        request_id: object,
        fallback_filename: str,
    ) -> dict[str, object]:
        parsed_body: dict[str, object] = {}
        try:
            parsed_body = resp.json()
        except Exception:
            pass
        resp_json: dict[str, object] = parsed_body if isinstance(parsed_body, dict) else {}

        if resp.status_code == 200:
            status_val = str(resp_json.get("status", "")).strip().lower()
            if status_val == "cancelled":
                return {
                    "type": "DOWNLOAD_REJECTED",
                    "request_id": request_id,
                    "error_code": "REQUEST_CANCELLED",
                    "reason": "Download cancelled in PyIDM.",
                }
            if status_val in ("prompted", "enqueued"):
                return {
                    "type": "DOWNLOAD_ACCEPTED",
                    "request_id": request_id,
                    "download_id": str(resp_json.get("download_id", "")),
                    "filename": str(resp_json.get("filename") or fallback_filename),
                    "status": status_val,
                }
            return {
                "type": "ERROR",
                "request_id": request_id,
                "error_code": "INVALID_RESPONSE",
                "error": f"Unexpected response status from desktop app: '{status_val}'",
            }

        detail = str(resp_json.get("detail") or f"Desktop API returned HTTP {resp.status_code}")
        if resp.status_code == 401:
            error_code = "AUTH_FAILED"
        elif resp.status_code == 408:
            error_code = "DIALOG_TIMEOUT"
        else:
            error_code = "REQUEST_REJECTED"
        return {
            "type": "DOWNLOAD_REJECTED",
            "request_id": request_id,
            "error_code": error_code,
            "reason": detail,
        }

    def _handle_parse_manifest(self, message: Mapping[str, object]) -> dict[str, object]:
        request_id = message.get("request_id")
        manifest_url = _optional_str(message.get("url")) or ""
        raw_content = message.get("content")
        manifest_content = raw_content if isinstance(raw_content, str) else ""

        if not manifest_url and not manifest_content:
            return {
                "type": "ERROR",
                "request_id": request_id,
                "error_code": "MISSING_MANIFEST",
                "error": "No manifest URL or content provided",
            }

        # If URL was provided without content, fetch it
        if not manifest_content and manifest_url:
            try:
                headers = HttpHeaders({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
                chunks = list(self.container.http_client.stream_full(manifest_url, headers))
                manifest_content = b"".join(chunks).decode("utf-8", errors="replace")
            except Exception as ex:
                logger.warning("Failed to fetch manifest at %s: %s", manifest_url, ex)

        variants: list[MediaVariant] = []
        if ManifestParser.is_hls(manifest_content or manifest_url):
            variants = ManifestParser.parse_hls(manifest_content, base_url=manifest_url)
        elif ManifestParser.is_dash(manifest_content or manifest_url):
            variants = ManifestParser.parse_dash(manifest_content, base_url=manifest_url)

        return {
            "type": "MANIFEST_VARIANTS",
            "request_id": request_id,
            "url": manifest_url,
            "variants": [
                {
                    "id": v.id,
                    "url": v.url,
                    "quality_label": v.quality_label,
                    "container": v.container,
                    "resolution": v.resolution,
                    "bitrate_bps": v.bitrate_bps,
                    "display_title": v.display_title,
                    "is_audio_only": v.is_audio_only,
                    "is_drm_protected": v.is_drm_protected,
                }
                for v in variants
            ],
        }

    def run_loop(self) -> None:
        """Continuous event loop reading from stdin and replying on stdout."""
        while not self._stop_event.is_set():
            message = self.read_message()
            if message is None:
                break  # EOF / parent browser closed connection / unrecoverable framing error
            try:
                response = self.handle_message(message)
            except Exception as ex:
                logger.exception("Unhandled error processing native message")
                response = {
                    "type": "ERROR",
                    "request_id": message.get("request_id"),
                    "error_code": "INTERNAL_ERROR",
                    "error": f"Native host internal error: {ex}",
                }
            if not self.send_message(self._with_loopback_credentials(response)):
                break

    def _with_loopback_credentials(self, response: dict[str, object]) -> dict[str, object]:
        """Piggyback the loopback REST API's port/secret onto every response.

        EXT-01: the extension has no other channel to learn this secret (a
        random, rotatable value persisted only in the desktop app's own
        settings file) -- it can only be handed over here, over the native
        messaging channel both sides already trust. The extension caches
        whatever it last saw, so that if the native messaging channel itself
        later breaks (host unregistered, process launch fails, port drops),
        it can still fall back to calling the desktop GUI's own loopback
        REST API directly instead of only ever getting PYIDM_UNAVAILABLE.
        """
        return {
            **response,
            "loopback_api_port": self.container.settings.api_port,
            "loopback_api_key": self.container.settings.api_secret_key,
        }
