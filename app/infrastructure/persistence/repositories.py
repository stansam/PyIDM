"""Concrete SQLAlchemy 2.0 implementations of download repositories."""

from __future__ import annotations

from pathlib import Path
from typing import cast

from sqlalchemy import Engine, delete, desc, select, update
from sqlalchemy.orm import Session, scoped_session

from app.domain.downloads.entities.download import Download
from app.domain.downloads.entities.segment import DownloadSegment
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.interfaces.repositories import (
    DownloadRepository,
    SegmentRepository,
)
from app.domain.downloads.value_objects.ids import DownloadId
from app.infrastructure.persistence.mappers import ModelMapper
from app.infrastructure.persistence.models import DownloadModel, DownloadSegmentModel

# Statuses considered "active" for get_active()'s startup recovery scan:
# non-terminal, not merely pending. Deliberately includes PAUSED/PAUSING --
# at startup, nothing should legitimately be mid-pause or already paused by
# a live orchestrator, so finding one here means a crash interrupted it and
# it needs reconciling (see RecoveryManager.scan_and_reconcile()).
_ACTIVE_STATUSES: tuple[DownloadStatus, ...] = (
    DownloadStatus.DOWNLOADING,
    DownloadStatus.QUEUED,
    DownloadStatus.INSPECTING,
    DownloadStatus.PAUSING,
    DownloadStatus.PAUSED,
    DownloadStatus.RESUMING,
    DownloadStatus.VERIFYING,
    DownloadStatus.ASSEMBLING,
)

# Statuses considered "currently consuming a concurrency-cap slot" for
# try_claim_active_slot()'s live, cross-process cap check. Deliberately
# narrower than _ACTIVE_STATUSES: PAUSED is an indefinite resting state (no
# live orchestrator thread anywhere), and PAUSING is a state a download can
# also become stuck in indefinitely (a hung backend, or an unresolved
# pause/cancel race); counting either here would let one at-rest or stuck
# download permanently occupy a slot no download is actually running in,
# starving the scheduler (AR-16). QUEUED is included even though it is
# also transient, since a download can legitimately be QUEUED in another
# process's claim window at the instant this count runs.
_SLOT_CONSUMING_STATUSES: tuple[DownloadStatus, ...] = (
    DownloadStatus.DOWNLOADING,
    DownloadStatus.QUEUED,
    DownloadStatus.INSPECTING,
    DownloadStatus.RESUMING,
    DownloadStatus.VERIFYING,
    DownloadStatus.ASSEMBLING,
)


def _validate_temp_file_path(path: str | None, temp_base_dir: Path) -> str | None:
    """Validate that temp_file_path is within the temp base directory (no path traversal)."""
    if path is None:
        return None
    try:
        resolved_path = Path(path).resolve()
        resolved_base = temp_base_dir.resolve()
        if not resolved_path.is_relative_to(resolved_base):
            raise ValueError(f"Path traversal attempt: {path} not within {temp_base_dir}")
        return path
    except Exception as e:
        raise ValueError(f"Invalid temp_file_path: {path} - {e}") from e


class SqlDownloadRepository(DownloadRepository):
    """SQLAlchemy 2.0 repository for the Download aggregate."""

    def __init__(self, session_factory: scoped_session[Session]) -> None:
        self._session_factory = session_factory

    def save(self, download: Download) -> None:
        model = ModelMapper.to_download_model(download)
        with self._session_factory() as session:
            session.merge(model)
            session.commit()

    def get_by_id(self, download_id: DownloadId) -> Download | None:
        with self._session_factory() as session:
            model = session.get(DownloadModel, str(download_id))
            if model is None:
                return None
            return ModelMapper.to_download_entity(model)

    def get_all(self) -> list[Download]:
        with self._session_factory() as session:
            stmt = select(DownloadModel).order_by(desc(DownloadModel.created_at))
            models = session.scalars(stmt).all()
            return [ModelMapper.to_download_entity(m) for m in models]

    def get_by_status(self, status: DownloadStatus) -> list[Download]:
        with self._session_factory() as session:
            stmt = (
                select(DownloadModel)
                .where(DownloadModel.status == status.value)
                .order_by(desc(DownloadModel.created_at))
            )
            models = session.scalars(stmt).all()
            return [ModelMapper.to_download_entity(m) for m in models]

    def get_active(self) -> list[Download]:
        with self._session_factory() as session:
            stmt = (
                select(DownloadModel)
                .where(DownloadModel.status.in_([s.value for s in _ACTIVE_STATUSES]))
                .order_by(desc(DownloadModel.created_at))
            )
            models = session.scalars(stmt).all()
            return [ModelMapper.to_download_entity(m) for m in models]

    def try_claim_active_slot(
        self, download_id: DownloadId, status: DownloadStatus, max_active: int
    ) -> bool:
        """Atomically check the DB-wide count of active downloads and, if under
        `max_active`, claim this download's slot by writing `status` -- all in
        one SQLite transaction.

        This is the cross-process counterpart to DownloadManager's in-memory
        `len(self._active_orchestrators) >= self.max_active_downloads` check:
        that dict is local to one process, so two independent processes
        sharing this same SQLite file (e.g. the GUI and the native-messaging
        host) each see their own, incomplete count and can together start
        more downloads than `max_active` allows. `BEGIN IMMEDIATE` acquires
        SQLite's single cross-process write lock up front (rather than
        lazily, as plain `BEGIN` would), so the count-then-claim sequence
        below is serialized against every other connection/process trying
        the same thing against this file, closing that race.

        The claimed download itself is excluded from the count: a download
        that is already active (e.g. being resumed, or re-entering this
        method idempotently) is just continuing to occupy the slot it
        already holds, not requesting a new one.

        Counts against `_SLOT_CONSUMING_STATUSES`, not `_ACTIVE_STATUSES`:
        a `PAUSED` (or indefinitely `PAUSING`) download holds no live
        orchestrator thread anywhere and must not permanently block this
        cap for every other download (AR-16) -- see that constant's
        docstring for the full rationale.
        """
        bind = self._session_factory.get_bind()
        if not isinstance(bind, Engine):
            raise RuntimeError(
                "try_claim_active_slot requires a Session bound directly to an Engine"
            )
        raw_connection = bind.raw_connection()
        try:
            cursor = raw_connection.cursor()
            try:
                cursor.execute("BEGIN IMMEDIATE")
                placeholders = ",".join("?" for _ in _SLOT_CONSUMING_STATUSES)
                cursor.execute(
                    f"SELECT COUNT(*) FROM downloads WHERE status IN ({placeholders}) AND id != ?",
                    (*(s.value for s in _SLOT_CONSUMING_STATUSES), str(download_id)),
                )
                row = cursor.fetchone()
                active_count = cast(int, row[0]) if row is not None else 0
                if active_count >= max_active:
                    raw_connection.rollback()
                    return False
                cursor.execute(
                    "UPDATE downloads SET status = ? WHERE id = ?",
                    (status.value, str(download_id)),
                )
                raw_connection.commit()
                return True
            finally:
                cursor.close()
        finally:
            raw_connection.close()

    def update_status(self, download_id: DownloadId, status: DownloadStatus) -> None:
        with self._session_factory() as session:
            stmt = (
                update(DownloadModel)
                .where(DownloadModel.id == str(download_id))
                .values(status=status.value)
            )
            session.execute(stmt)
            session.commit()

    def delete(self, download_id: DownloadId) -> None:
        with self._session_factory() as session:
            stmt = delete(DownloadModel).where(DownloadModel.id == str(download_id))
            session.execute(stmt)
            session.commit()


class SqlSegmentRepository(SegmentRepository):
    """SQLAlchemy 2.0 repository for byte-range segments."""

    def __init__(self, session_factory: scoped_session[Session], temp_base_dir: Path) -> None:
        self._session_factory = session_factory
        self._temp_base_dir = temp_base_dir

    def save_all(self, segments: list[DownloadSegment]) -> None:
        with self._session_factory() as session:
            for seg in segments:
                # Validate temp_file_path before saving
                if seg.temp_file_path:
                    _validate_temp_file_path(str(seg.temp_file_path), self._temp_base_dir)
                model = ModelMapper.to_segment_model(seg)
                session.merge(model)
            session.commit()

    def get_by_download_id(self, download_id: DownloadId) -> list[DownloadSegment]:
        with self._session_factory() as session:
            stmt = (
                select(DownloadSegmentModel)
                .where(DownloadSegmentModel.download_id == str(download_id))
                .order_by(DownloadSegmentModel.segment_index)
            )
            models = session.scalars(stmt).all()
            return [ModelMapper.to_segment_entity(m) for m in models]

    def update_segment(self, segment: DownloadSegment) -> None:
        with self._session_factory() as session:
            # Validate temp_file_path before updating
            if segment.temp_file_path:
                _validate_temp_file_path(str(segment.temp_file_path), self._temp_base_dir)
            stmt = (
                update(DownloadSegmentModel)
                .where(DownloadSegmentModel.id == str(segment.id))
                .values(
                    downloaded_bytes=segment.downloaded_bytes,
                    status=segment.status.value,
                    retry_count=segment.retry_count,
                    temp_file_path=str(segment.temp_file_path)
                    if segment.temp_file_path
                    else None,
                    completed_at=int(segment.completed_at.timestamp() * 1000)
                    if segment.completed_at
                    else None,
                )
            )
            session.execute(stmt)
            session.commit()

    def delete_by_download_id(self, download_id: DownloadId) -> None:
        with self._session_factory() as session:
            stmt = delete(DownloadSegmentModel).where(
                DownloadSegmentModel.download_id == str(download_id)
            )
            session.execute(stmt)
            session.commit()

    def update_segments_batch(self, segments: list[DownloadSegment]) -> None:
        """Batch update multiple segments in a single transaction for performance."""
        with self._session_factory() as session:
            mappings = [
                {
                    "id": str(seg.id),
                    "downloaded_bytes": seg.downloaded_bytes,
                    "status": seg.status.value,
                    "retry_count": seg.retry_count,
                    "temp_file_path": str(seg.temp_file_path) if seg.temp_file_path else None,
                    "completed_at": int(seg.completed_at.timestamp() * 1000)
                    if seg.completed_at
                    else None,
                }
                for seg in segments
            ]
            session.bulk_update_mappings(DownloadSegmentModel, mappings)
            session.commit()
