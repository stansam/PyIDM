"""Domain service enforcing strict download state transitions."""

from __future__ import annotations

from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.exceptions.domain_errors import InvalidTransitionError

# Valid transition rule table
_VALID_TRANSITIONS: dict[DownloadStatus, frozenset[DownloadStatus]] = {
    DownloadStatus.PENDING: frozenset(
        {DownloadStatus.INSPECTING, DownloadStatus.QUEUED, DownloadStatus.CANCELLED}
    ),
    DownloadStatus.QUEUED: frozenset(
        {DownloadStatus.INSPECTING, DownloadStatus.DOWNLOADING, DownloadStatus.CANCELLED, DownloadStatus.PENDING}
    ),
    DownloadStatus.INSPECTING: frozenset(
        {
            DownloadStatus.QUEUED,
            DownloadStatus.DOWNLOADING,
            DownloadStatus.FAILED,
            DownloadStatus.CANCELLED,
            DownloadStatus.PENDING,
            # A pause/cancel request can race in while still inspecting;
            # PAUSING must be a legal target so set_status() doesn't fall
            # back to an unvalidated direct assignment (AR-3).
            DownloadStatus.PAUSING,
        }
    ),
    DownloadStatus.DOWNLOADING: frozenset(
        {
            DownloadStatus.PAUSING,
            DownloadStatus.VERIFYING,
            DownloadStatus.FAILED,
            DownloadStatus.CANCELLED,
            # Specialized backends (HLS/DASH/YouTube/Mux) perform their own
            # internal muxing and never pass through this engine's separate
            # VERIFYING/ASSEMBLING phases, so DOWNLOADING -> COMPLETED is a
            # second, legitimate completion path alongside ASSEMBLING -> COMPLETED.
            DownloadStatus.COMPLETED,
        }
    ),
    DownloadStatus.PAUSING: frozenset({DownloadStatus.PAUSED, DownloadStatus.FAILED}),
    DownloadStatus.PAUSED: frozenset({DownloadStatus.RESUMING, DownloadStatus.CANCELLED}),
    DownloadStatus.RESUMING: frozenset(
        {
            DownloadStatus.DOWNLOADING,
            DownloadStatus.FAILED,
            DownloadStatus.CANCELLED,
            # Same race as INSPECTING above, but while re-inspecting/resuming.
            DownloadStatus.PAUSING,
        }
    ),
    DownloadStatus.VERIFYING: frozenset(
        {
            DownloadStatus.ASSEMBLING,
            DownloadStatus.FAILED,
            # A pause/cancel can race in during this brief, near-atomic
            # finalization phase too; both must be legal targets (AR-3).
            DownloadStatus.PAUSING,
            DownloadStatus.CANCELLED,
        }
    ),
    DownloadStatus.ASSEMBLING: frozenset(
        {
            DownloadStatus.COMPLETED,
            DownloadStatus.FAILED,
            DownloadStatus.PAUSED,
            # Root cause of the reproduced bug: pausing mid-assembly used to
            # force this transition through set_status()'s unvalidated
            # fallback, leaving the orchestrator's subsequent mark_completed()
            # call to find status==PAUSING and raise (AR-3).
            DownloadStatus.PAUSING,
            DownloadStatus.CANCELLED,
        }
    ),
    DownloadStatus.COMPLETED: frozenset(),  # Terminal
    DownloadStatus.FAILED: frozenset(
        {DownloadStatus.PENDING}  # Manual retry resets to PENDING
    ),
    DownloadStatus.CANCELLED: frozenset(),  # Terminal
}


class DownloadStateValidator:
    """Validates state machine transitions against defined invariants."""

    @staticmethod
    def validate(current: DownloadStatus, next_state: DownloadStatus) -> None:
        """Raise InvalidTransitionError if transition is illegal."""
        allowed = _VALID_TRANSITIONS.get(current, frozenset())
        if next_state not in allowed:
            raise InvalidTransitionError(current.value, next_state.value)

    @staticmethod
    def valid_next_states(current: DownloadStatus) -> frozenset[DownloadStatus]:
        """Return all legal states that can follow the current state."""
        return _VALID_TRANSITIONS.get(current, frozenset())
