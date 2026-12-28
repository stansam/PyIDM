"""Unit tests for STORE-05: Content-MD5/Digest header parsing into HttpResponseMetadata."""

from __future__ import annotations

import base64
import hashlib

from app.infrastructure.networking.response_metadata import HttpResponseMetadata

_BODY = b"hello world"
_MD5_HEX = hashlib.md5(_BODY).hexdigest()  # noqa: S324
_MD5_B64 = base64.b64encode(hashlib.md5(_BODY).digest()).decode()  # noqa: S324
_SHA256_HEX = hashlib.sha256(_BODY).hexdigest()
_SHA256_B64 = base64.b64encode(hashlib.sha256(_BODY).digest()).decode()


def test_parses_content_md5_header_into_hex_checksum() -> None:
    meta = HttpResponseMetadata.from_headers(
        200, {"Content-MD5": _MD5_B64}, "https://example.com/file.bin"
    )
    assert meta.checksum == _MD5_HEX
    assert meta.checksum_algo == "md5"


def test_parses_digest_header_sha256_into_hex_checksum() -> None:
    meta = HttpResponseMetadata.from_headers(
        200, {"Digest": f"sha-256={_SHA256_B64}"}, "https://example.com/file.bin"
    )
    assert meta.checksum == _SHA256_HEX
    assert meta.checksum_algo == "sha256"


def test_parses_digest_header_with_multiple_algorithms_picks_a_supported_one() -> None:
    meta = HttpResponseMetadata.from_headers(
        200,
        {"Digest": f"unknown-algo=abcd, sha-256={_SHA256_B64}"},
        "https://example.com/file.bin",
    )
    assert meta.checksum == _SHA256_HEX
    assert meta.checksum_algo == "sha256"


def test_missing_checksum_headers_yields_none() -> None:
    meta = HttpResponseMetadata.from_headers(
        200, {"Content-Length": "11"}, "https://example.com/file.bin"
    )
    assert meta.checksum is None
    assert meta.checksum_algo is None


def test_malformed_content_md5_is_ignored_rather_than_raising() -> None:
    meta = HttpResponseMetadata.from_headers(
        200, {"Content-MD5": "not-valid-base64!!"}, "https://example.com/file.bin"
    )
    assert meta.checksum is None
    assert meta.checksum_algo is None
