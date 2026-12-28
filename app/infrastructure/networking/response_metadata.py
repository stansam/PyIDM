"""HTTP response representation returned by stream clients."""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass

from app.domain.downloads.value_objects.headers import HttpHeaders

# Digest algorithm names (RFC 9530) mapped to hashlib's names, used by
# FileAssembler._compute_checksum.
_DIGEST_ALGO_TO_HASHLIB = {"md5": "md5", "sha256": "sha256", "sha1": "sha1"}


def _parse_checksum(h: HttpHeaders) -> tuple[str | None, str | None]:
    """Extract a hex-encoded checksum and its hashlib algorithm name from
    Content-MD5 (RFC 1864) or Digest (RFC 9530), if either is present and
    well-formed. Most servers send neither, so None/None is the common case.
    """
    content_md5 = h.get("content-md5")
    if content_md5:
        try:
            return base64.b64decode(content_md5.strip()).hex(), "md5"
        except (binascii.Error, ValueError):
            pass

    digest = h.get("digest")
    if digest:
        for part in digest.split(","):
            algo, sep, value = part.strip().partition("=")
            if not sep:
                continue
            algo_key = _DIGEST_ALGO_TO_HASHLIB.get(algo.strip().lower().replace("-", ""))
            if not algo_key:
                continue
            try:
                return base64.b64decode(value.strip()).hex(), algo_key
            except (binascii.Error, ValueError):
                continue

    return None, None


@dataclass(frozen=True, slots=True)
class HttpResponseMetadata:
    """Parsed HTTP response headers and status attributes."""

    status_code: int
    headers: HttpHeaders
    final_url: str
    content_length: int | None = None
    accept_ranges: bool = False
    etag: str | None = None
    last_modified: str | None = None
    content_type: str | None = None
    content_disposition: str | None = None
    checksum: str | None = None
    checksum_algo: str | None = None

    @classmethod
    def from_headers(
        cls, status_code: int, headers: dict[str, str], final_url: str
    ) -> HttpResponseMetadata:
        h = HttpHeaders(headers)
        cl_str = h.get("content-length")
        content_len = int(cl_str) if cl_str and cl_str.isdigit() else None

        ar_raw = h.get("accept-ranges")
        ar_str = ar_raw.lower() if ar_raw else ""
        accept_ranges = "bytes" in ar_str

        checksum, checksum_algo = _parse_checksum(h)

        return cls(
            status_code=status_code,
            headers=h,
            final_url=final_url,
            content_length=content_len,
            accept_ranges=accept_ranges,
            etag=h.get("etag"),
            last_modified=h.get("last-modified"),
            content_type=h.get("content-type"),
            content_disposition=h.get("content-disposition"),
            checksum=checksum,
            checksum_algo=checksum_algo,
        )
