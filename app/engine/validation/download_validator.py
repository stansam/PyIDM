"""Strict post-download completion and integrity validator."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app.domain.downloads.entities.download import Download


@dataclass(frozen=True)
class ValidationResult:
    """Result of validating a completed download artifact."""

    ok: bool
    reason: str = ""


class DownloadValidator:
    """Validates that a downloaded file is non-empty, matches expected size, and is not HTML/manifest."""

    _HTML_PREFIXES = (b"<!doctype html", b"<html", b"<head", b"<body")
    _MANIFEST_PREFIXES = (b"#extm3u", b"<?xml", b"<mpd")

    @classmethod
    def validate(cls, download: Download, output_path: Path) -> ValidationResult:
        """Validate the final output file for `download`."""
        if not output_path.exists() or not output_path.is_file():
            return ValidationResult(ok=False, reason=f"Output file missing: {output_path}")

        actual_size = output_path.stat().st_size
        if actual_size <= 0:
            return ValidationResult(ok=False, reason="Downloaded file is empty (0 bytes).")

        if download.total_size > 0 and actual_size != download.total_size:
            return ValidationResult(
                ok=False,
                reason=f"Size mismatch: expected {download.total_size} bytes, got {actual_size} bytes.",
            )

        # Sniff first 256 bytes to reject HTML error pages or raw manifests saved as media
        try:
            with output_path.open("rb") as f:
                head = f.read(256).lstrip().lower()
        except OSError as exc:
            return ValidationResult(ok=False, reason=f"Unable to read output file: {exc}")

        if any(head.startswith(p) for p in cls._HTML_PREFIXES):
            return ValidationResult(
                ok=False,
                reason="Server returned an HTML page instead of the requested media.",
            )

        ext = output_path.suffix.lower()
        if ext not in (".m3u8", ".mpd", ".xml", ".txt") and any(
            head.startswith(p) for p in cls._MANIFEST_PREFIXES
        ):
            return ValidationResult(
                ok=False,
                reason="Downloaded a raw streaming manifest instead of media segments.",
            )

        return ValidationResult(ok=True)
