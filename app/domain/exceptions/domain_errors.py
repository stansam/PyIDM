"""Domain exception hierarchy for PyIDM."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.domain.downloads.entities.download import Download


class PyIDMDomainError(Exception):
    """Base exception for all domain logic violations."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class InvalidTransitionError(PyIDMDomainError):
    """Raised when an illegal state machine transition is attempted."""

    def __init__(self, current_state: str, attempted_state: str) -> None:
        super().__init__(f"Invalid state transition from '{current_state}' to '{attempted_state}'")
        self.current_state = current_state
        self.attempted_state = attempted_state


class InvalidUrlError(PyIDMDomainError):
    """Raised when a download URL is invalid or uses an unsupported scheme."""

    def __init__(self, url: str, reason: str) -> None:
        super().__init__(f"Invalid download URL '{url}': {reason}")
        self.url = url
        self.reason = reason


class InvalidSegmentError(PyIDMDomainError):
    """Raised when segment offsets or properties are invalid."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"Segment invariant violation: {reason}")


class DownloadNotFoundError(PyIDMDomainError):
    """Raised when a requested download ID does not exist."""

    def __init__(self, download_id: str) -> None:
        super().__init__(f"Download not found: {download_id}")
        self.download_id = download_id


class QueueNotFoundError(PyIDMDomainError):
    """Raised when a requested queue ID does not exist."""

    def __init__(self, queue_id: str) -> None:
        super().__init__(f"Queue not found: {queue_id}")
        self.queue_id = queue_id


class InvalidFilenameError(PyIDMDomainError):
    """Raised when a filename contains illegal characters or path traversal."""

    def __init__(self, filename: str, reason: str) -> None:
        super().__init__(f"Invalid destination filename '{filename}': {reason}")
        self.filename = filename
        self.reason = reason


class ResourceChangedError(PyIDMDomainError):
    """Raised when a resumed download's remote resource no longer matches the
    ETag/Last-Modified validator recorded for it, signalling that the bytes
    already saved to disk can no longer be trusted to belong to the same file."""

    def __init__(self, url: str) -> None:
        super().__init__(
            f"Resource at '{url}' changed since it was last downloaded; cannot safely resume"
        )
        self.url = url


class DuplicateDownloadError(PyIDMDomainError):
    """Raised when a new download's resolved destination path is already
    targeted by an existing non-terminal download; two concurrent
    orchestrators writing to the same file would corrupt each other's
    output, so an interactive caller should confirm with the user before
    proceeding anyway."""

    def __init__(self, existing: Download) -> None:
        super().__init__(
            f"'{existing.filename}' is already queued or downloading to this destination"
        )
        self.existing = existing


class RangeNotSupportedError(PyIDMDomainError):
    """Raised when a server ignores a byte-range request and returns the full
    resource as a 200 response instead of a 206 partial response, meaning a
    segment worker would otherwise write the entire file into its own slice
    of a multi-segment download and corrupt the final assembly."""

    def __init__(self, url: str) -> None:
        super().__init__(
            f"Server at '{url}' did not honor the requested byte range "
            "(returned the full resource instead of a partial response)"
        )
        self.url = url
