"""Integration tests for recovery manager."""

from __future__ import annotations

import tempfile
import threading
from pathlib import Path

import pytest

from app.domain.downloads.entities.download import Download
from app.domain.downloads.entities.segment import DownloadSegment
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.enums.segment_status import SegmentStatus
from app.domain.downloads.enums.strategy import DownloadStrategy
from app.domain.downloads.value_objects.byte_range import ByteRange
from app.domain.downloads.value_objects.ids import (
    DownloadId,
    create_download_id,
    create_segment_id,
)
from app.domain.downloads.value_objects.url import DownloadUrl
from app.engine.downloader.orchestrator import DownloadOrchestrator
from app.engine.recovery.recovery_manager import RecoveryManager
from app.infrastructure.filesystem.manifest_storage import JsonManifestStorage
from app.infrastructure.networking.http_stream_client import HttpStreamClient
from app.infrastructure.persistence.database import (
    create_session_factory,
    create_sqlite_engine,
    init_database,
)
from app.infrastructure.persistence.repositories import SqlDownloadRepository, SqlSegmentRepository
from tests.fixtures.mock_http_server import MockHttpHandler, MockHttpServer


class TestRecoveryManager:
    """Integration tests for RecoveryManager."""

    def setup_method(self) -> None:

        """Set up test fixtures."""
        self.temp_dir = Path(tempfile.mkdtemp())
        self.db_path = self.temp_dir / "test.db"

        # Create database
        self.engine = create_sqlite_engine(self.db_path)
        init_database(self.engine)
        self.session_factory = create_session_factory(self.engine)

        # Create repositories
        self.download_repo = SqlDownloadRepository(self.session_factory)
        self.segment_repo = SqlSegmentRepository(self.session_factory, self.temp_dir)
        self.manifest_storage = JsonManifestStorage(self.temp_dir)

        # Create recovery manager
        self.recovery_manager = RecoveryManager(
            download_repo=self.download_repo,
            segment_repo=self.segment_repo,
            manifest_storage=self.manifest_storage,
        )

    def teardown_method(self) -> None:

        """Clean up."""
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def create_download(self, status: DownloadStatus = DownloadStatus.DOWNLOADING) -> Download:
        """Create a test download."""
        return Download(
            id=create_download_id(),
            url=DownloadUrl.parse("http://example.com/file.zip"),
            destination_directory=self.temp_dir,
            filename="file.zip",
            status=status,
            strategy=DownloadStrategy.SEGMENTED,
            total_size=10000,
            downloaded_bytes=0,
        )

    def create_segment(self, download_id: DownloadId, index: int, start: int, end: int,
                       status: SegmentStatus = SegmentStatus.COMPLETED,
                       downloaded_bytes: int | None = None) -> DownloadSegment:
        """Create a test segment with temp file."""
        if downloaded_bytes is None:
            downloaded_bytes = end - start + 1

        temp_file = self.temp_dir / str(download_id) / f"segment_{index:03d}.part"
        temp_file.parent.mkdir(parents=True, exist_ok=True)
        temp_file.write_bytes(b"X" * downloaded_bytes)

        return DownloadSegment(
            id=create_segment_id(),
            download_id=download_id,
            segment_index=index,
            byte_range=ByteRange(start=start, end=end),
            status=status,
            downloaded_bytes=downloaded_bytes,
            temp_file_path=temp_file,
        )

    def test_recovery_normal(self) -> None:

        """Test paused download resumes correctly."""
        # Create download in DOWNLOADING state
        dl = self.create_download(DownloadStatus.DOWNLOADING)
        self.download_repo.save(dl)

        # Create segments
        seg1 = self.create_segment(dl.id, 0, 0, 4999, SegmentStatus.COMPLETED, 5000)
        seg2 = self.create_segment(dl.id, 1, 5000, 9999, SegmentStatus.DOWNLOADING, 3000)
        self.segment_repo.save_all([seg1, seg2])

        # Save manifest
        from datetime import UTC, datetime

        from app.infrastructure.filesystem.manifest_storage import DownloadManifest, SegmentRecord
        manifest = DownloadManifest(
            download_id=str(dl.id),
            total_size=10000,
            strategy=DownloadStrategy.SEGMENTED.value,
            etag=None,
            last_modified=None,
            created_at=datetime.now(UTC).isoformat(),
            segments=[
                SegmentRecord(
                    id=str(seg1.id),
                    segment_index=0,
                    start_byte=0,
                    end_byte=4999,
                    downloaded_bytes=5000,
                    status=SegmentStatus.COMPLETED.value,
                    temp_file_path=str(seg1.temp_file_path),
                ),
                SegmentRecord(
                    id=str(seg2.id),
                    segment_index=1,
                    start_byte=5000,
                    end_byte=9999,
                    downloaded_bytes=3000,
                    status=SegmentStatus.DOWNLOADING.value,
                    temp_file_path=str(seg2.temp_file_path),
                ),
            ],
        )
        self.manifest_storage.save(manifest)

        # Run recovery
        candidates = self.recovery_manager.scan_and_reconcile()

        assert len(candidates) == 1
        candidate = candidates[0]
        assert candidate.is_recoverable
        assert candidate.reconciled_bytes == 8000  # 5000 + 3000
        assert candidate.download.status == DownloadStatus.PAUSED

    def test_recovery_missing_manifest(self) -> None:

        """Test recovery works without manifest."""
        dl = self.create_download(DownloadStatus.DOWNLOADING)
        self.download_repo.save(dl)

        seg1 = self.create_segment(dl.id, 0, 0, 4999, SegmentStatus.COMPLETED, 5000)
        seg2 = self.create_segment(dl.id, 1, 5000, 9999, SegmentStatus.COMPLETED, 5000)
        self.segment_repo.save_all([seg1, seg2])

        # No manifest saved

        candidates = self.recovery_manager.scan_and_reconcile()

        assert len(candidates) == 1
        candidate = candidates[0]
        assert candidate.is_recoverable
        assert candidate.reconciled_bytes == 10000

    def test_recovery_missing_segments(self) -> None:

        """Test partial download detected, bytes clamped."""
        dl = self.create_download(DownloadStatus.DOWNLOADING)
        self.download_repo.save(dl)

        # Only one segment exists on disk
        seg1 = self.create_segment(dl.id, 0, 0, 4999, SegmentStatus.COMPLETED, 5000)
        # seg2 missing from disk but in DB
        seg2 = DownloadSegment(
            id=create_segment_id(),
            download_id=dl.id,
            segment_index=1,
            byte_range=ByteRange(start=5000, end=9999),
            status=SegmentStatus.COMPLETED,
            downloaded_bytes=5000,
            temp_file_path=self.temp_dir / str(dl.id) / "segment_001.part",  # Doesn't exist
        )
        self.segment_repo.save_all([seg1, seg2])

        candidates = self.recovery_manager.scan_and_reconcile()

        assert len(candidates) == 1
        candidate = candidates[0]
        # seg2 should be clamped to 0 since file missing
        assert candidate.reconciled_bytes == 5000

    def test_recovery_corrupted_manifest(self) -> None:

        """Test recovery doesn't crash on corrupted manifest."""
        dl = self.create_download(DownloadStatus.DOWNLOADING)
        self.download_repo.save(dl)

        seg1 = self.create_segment(dl.id, 0, 0, 4999, SegmentStatus.COMPLETED, 5000)
        self.segment_repo.save_all([seg1])

        # Write corrupted manifest
        manifest_path = self.manifest_storage.get_manifest_path(dl.id)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text("{ invalid json }")

        candidates = self.recovery_manager.scan_and_reconcile()

        assert len(candidates) == 1
        candidate = candidates[0]
        assert candidate.is_recoverable
        assert candidate.reconciled_bytes == 5000

    def test_recovery_db_manifest_inconsistency(self) -> None:

        """Test DB used as source of truth when manifest differs."""
        dl = self.create_download(DownloadStatus.DOWNLOADING)
        self.download_repo.save(dl)

        seg1 = self.create_segment(dl.id, 0, 0, 4999, SegmentStatus.COMPLETED, 5000)
        self.segment_repo.save_all([seg1])

        # Manifest says 4000 bytes but DB says 5000 (valid - less than segment length)
        from datetime import UTC, datetime

        from app.infrastructure.filesystem.manifest_storage import DownloadManifest, SegmentRecord
        manifest = DownloadManifest(
            download_id=str(dl.id),
            total_size=10000,
            strategy=DownloadStrategy.SEGMENTED.value,
            etag=None,
            last_modified=None,
            created_at=datetime.now(UTC).isoformat(),
            segments=[
                SegmentRecord(
                    id=str(seg1.id),
                    segment_index=0,
                    start_byte=0,
                    end_byte=4999,
                    downloaded_bytes=4000,  # Different from DB (5000)!
                    status=SegmentStatus.COMPLETED.value,
                    temp_file_path=str(seg1.temp_file_path),
                ),
            ],
        )
        self.manifest_storage.save(manifest)

        candidates = self.recovery_manager.scan_and_reconcile()

        assert len(candidates) == 1
        candidate = candidates[0]
        # Recovery uses actual disk size (5000) as source of truth
        # The manifest value (4000) is ignored in favor of disk reality
        assert candidate.reconciled_bytes == 5000

    def test_recovery_interrupted_assembly(self) -> None:

        """Test .assembling file detected and handled."""
        dl = self.create_download(DownloadStatus.ASSEMBLING)
        self.download_repo.save(dl)

        seg1 = self.create_segment(dl.id, 0, 0, 4999, SegmentStatus.COMPLETED, 5000)
        seg2 = self.create_segment(dl.id, 1, 5000, 9999, SegmentStatus.COMPLETED, 5000)
        self.segment_repo.save_all([seg1, seg2])

        # Create .assembling file
        assembling_file = self.temp_dir / "file.zip.assembling"
        assembling_file.write_bytes(b"partial assembly")

        candidates = self.recovery_manager.scan_and_reconcile()

        assert len(candidates) == 1
        candidate = candidates[0]
        # Should recover to PAUSED state
        assert candidate.download.status == DownloadStatus.PAUSED

    def test_recovery_repeated(self) -> None:

        """Test idempotent, no duplicate state changes."""
        dl = self.create_download(DownloadStatus.DOWNLOADING)
        self.download_repo.save(dl)

        seg1 = self.create_segment(dl.id, 0, 0, 4999, SegmentStatus.COMPLETED, 5000)
        self.segment_repo.save_all([seg1])

        # Run recovery twice
        candidates1 = self.recovery_manager.scan_and_reconcile()
        candidates2 = self.recovery_manager.scan_and_reconcile()

        assert len(candidates1) == 1
        assert len(candidates2) == 1
        # Both should report same reconciled bytes
        assert candidates1[0].reconciled_bytes == candidates2[0].reconciled_bytes

    def test_recovery_duplicate_prevention(self) -> None:

        """Test same download not recovered twice."""
        dl = self.create_download(DownloadStatus.DOWNLOADING)
        self.download_repo.save(dl)

        seg1 = self.create_segment(dl.id, 0, 0, 4999, SegmentStatus.COMPLETED, 5000)
        self.segment_repo.save_all([seg1])

        candidates = self.recovery_manager.scan_and_reconcile()

        assert len(candidates) == 1
        # Second call should not create duplicate
        candidates2 = self.recovery_manager.scan_and_reconcile()
        assert len(candidates2) == 1

    def test_recovery_orphaned_segments(self) -> None:

        """Test filesystem scan finds and recovers orphaned temp dirs."""
        # Create temp dir with manifest but no DB record
        orphan_id = create_download_id()
        orphan_dir = self.temp_dir / str(orphan_id)
        orphan_dir.mkdir()

        # Create segment file
        seg_file = orphan_dir / "segment_000.part"
        seg_file.write_bytes(b"X" * 5000)

        # Create manifest
        from datetime import UTC, datetime

        from app.infrastructure.filesystem.manifest_storage import DownloadManifest, SegmentRecord
        manifest = DownloadManifest(
            download_id=str(orphan_id),
            total_size=5000,
            strategy=DownloadStrategy.SINGLE_STREAM.value,
            etag=None,
            last_modified=None,
            created_at=datetime.now(UTC).isoformat(),
            segments=[
                SegmentRecord(
                    id=str(create_segment_id()),
                    segment_index=0,
                    start_byte=0,
                    end_byte=4999,
                    downloaded_bytes=5000,
                    status=SegmentStatus.COMPLETED.value,
                    temp_file_path=str(seg_file),
                ),
            ],
        )
        self.manifest_storage.save(manifest)

        # Run orphaned scan
        candidates = self.recovery_manager.scan_orphaned_temp_dirs()

        assert len(candidates) == 1
        candidate = candidates[0]
        assert candidate.is_recoverable
        assert candidate.reconciled_bytes == 5000
        # Should have created DB records
        assert self.download_repo.get_by_id(orphan_id) is not None
        # STORE-02: the real URL is unknown from a temp dir + manifest alone, so
        # this must land in FAILED with a clear message, never a silently
        # auto-resumable PENDING row pointed at a placeholder URL.
        assert candidate.download.status == DownloadStatus.FAILED
        assert candidate.download.error_message is not None
        assert "Refresh Link" in candidate.download.error_message

    def test_recovery_invalid_state_transitions(self) -> None:

        """Test QUEUED/INSPECTING/RESUMING/VERIFYING/ASSEMBLING handled correctly."""
        for status in [
            DownloadStatus.QUEUED,
            DownloadStatus.INSPECTING,
            DownloadStatus.RESUMING,
            DownloadStatus.VERIFYING,
            DownloadStatus.ASSEMBLING,
        ]:
            # Create fresh download for each status
            dl = self.create_download(status)
            self.download_repo.save(dl)

            seg1 = self.create_segment(dl.id, 0, 0, 4999, SegmentStatus.COMPLETED, 5000)
            self.segment_repo.save_all([seg1])

            candidates = self.recovery_manager.scan_and_reconcile()

            # Filter to only the download we just created
            our_candidates = [c for c in candidates if c.download.id == dl.id]
            assert len(our_candidates) == 1, f"Expected 1 candidate for {status}, got {len(our_candidates)}"
            candidate = our_candidates[0]
            # QUEUED/INSPECTING should go to PENDING
            if status in (DownloadStatus.QUEUED, DownloadStatus.INSPECTING):
                assert candidate.download.status == DownloadStatus.PENDING, f"For {status}, expected PENDING but got {candidate.download.status}"
            # STORE-01: a crash during VERIFYING means assembly never actually ran, so
            # recovery must not claim COMPLETED without ever having verified the output
            # file. It goes to PAUSED, same as ASSEMBLING, and a real Resume re-runs
            # assembly/validation before the download can become COMPLETED for real.
            elif status == DownloadStatus.VERIFYING:
                assert candidate.download.status == DownloadStatus.PAUSED, f"For {status}, expected PAUSED but got {candidate.download.status}"
            # ASSEMBLING goes to PAUSED (assembly was interrupted)
            elif status == DownloadStatus.ASSEMBLING:
                assert candidate.download.status == DownloadStatus.PAUSED, f"For {status}, expected PAUSED but got {candidate.download.status}"
            # RESUMING goes to PAUSED
            else:
                assert candidate.download.status == DownloadStatus.PAUSED, f"For {status}, expected PAUSED but got {candidate.download.status}"

            # Clean up for next iteration
            self.download_repo.delete(dl.id)
            # Also clean up segments
            with self.session_factory() as session:
                from sqlalchemy import delete

                from app.infrastructure.persistence.models import DownloadSegmentModel
                stmt = delete(DownloadSegmentModel).where(DownloadSegmentModel.download_id == str(dl.id))
                session.execute(stmt)
                session.commit()

    def test_recovery_assembling_state(self) -> None:

        """Test .assembling file checked, assembly completed or reset."""
        dl = self.create_download(DownloadStatus.ASSEMBLING)
        self.download_repo.save(dl)

        seg1 = self.create_segment(dl.id, 0, 0, 4999, SegmentStatus.COMPLETED, 5000)
        seg2 = self.create_segment(dl.id, 1, 5000, 9999, SegmentStatus.COMPLETED, 5000)
        self.segment_repo.save_all([seg1, seg2])

        # Create complete .assembling file
        assembling_file = self.temp_dir / "file.zip.assembling"
        assembling_file.write_bytes(b"X" * 10000)

        candidates = self.recovery_manager.scan_and_reconcile()

        assert len(candidates) == 1
        candidate = candidates[0]
        # Should recover to PAUSED (assembly was interrupted)
        assert candidate.download.status == DownloadStatus.PAUSED


def test_store_01_crash_during_verifying_recovers_safely_and_self_heals_on_resume(
    tmp_path: Path,
) -> None:
    """STORE-01 regression: a crash while VERIFYING must not report COMPLETED
    without the output file ever actually having been assembled/validated, and
    a plain Resume afterward must still be able to complete it for real."""
    server = MockHttpServer()
    server.start()
    try:
        db_path = tmp_path / "test.db"
        engine = create_sqlite_engine(db_path)
        init_database(engine)
        session_factory = create_session_factory(engine)

        dl_repo = SqlDownloadRepository(session_factory)
        seg_repo = SqlSegmentRepository(session_factory, tmp_path / ".pyidm_temp")
        manifest_storage = JsonManifestStorage(tmp_path / ".pyidm_temp")

        payload_len = len(MockHttpHandler.payload)
        dl_id = create_download_id()
        download = Download(
            id=dl_id,
            url=DownloadUrl.parse(server.url),
            destination_directory=tmp_path,
            filename="verifying_crash.bin",
            connection_count=1,
            total_size=payload_len,
            status=DownloadStatus.VERIFYING,
            strategy=DownloadStrategy.SINGLE_STREAM,
        )
        dl_repo.save(download)

        # All bytes are on disk (segments fully downloaded), but the crash happened
        # before assemble() ever ran, so the final output file does not exist.
        temp_dir = manifest_storage.get_manifest_path(dl_id).parent
        temp_dir.mkdir(parents=True, exist_ok=True)
        part_file = temp_dir / "segment_000.part"
        part_file.write_bytes(MockHttpHandler.payload)

        seg = DownloadSegment(
            id=create_segment_id(),
            download_id=dl_id,
            segment_index=0,
            byte_range=ByteRange(start=0, end=payload_len - 1),
            status=SegmentStatus.COMPLETED,
            downloaded_bytes=payload_len,
            temp_file_path=part_file,
        )
        seg_repo.save_all([seg])
        assert not download.final_path.exists()

        recovery = RecoveryManager(dl_repo, seg_repo, manifest_storage)
        candidates = recovery.scan_and_reconcile()

        assert len(candidates) == 1
        recovered = candidates[0].download
        assert recovered.status == DownloadStatus.PAUSED
        assert not recovered.final_path.exists()  # not falsely reported COMPLETED

        # A plain resume (no special recovery-aware code) now actually assembles
        # and validates the file for real before it can become COMPLETED.
        http_client = HttpStreamClient()
        orchestrator = DownloadOrchestrator(
            download=recovered,
            download_repo=dl_repo,
            segment_repo=seg_repo,
            manifest_storage=manifest_storage,
            http_client=http_client,
        )
        result = orchestrator.run()

        assert result is True
        # mypy narrows recovered.status to Literal[PAUSED] from the assertion
        # above and (incorrectly) treats it as still true after orchestrator.run()
        # mutates it in place; comparing .value sidesteps that false positive.
        assert recovered.status.value == DownloadStatus.COMPLETED.value
        assert recovered.final_path.read_bytes() == MockHttpHandler.payload

        http_client.close()
    finally:
        server.stop()


def test_store_02_orphaned_temp_dir_lands_in_failed_and_refresh_link_then_resumes(
    tmp_path: Path,
) -> None:
    """STORE-02 regression: an orphaned temp dir + manifest with no DB record and
    no known URL must land in FAILED (not a silently-resumable PENDING pointed at
    a placeholder URL), and Refresh Link + Resume must be able to complete it once
    the user supplies the real URL."""
    server = MockHttpServer()
    server.start()
    try:
        db_path = tmp_path / "test.db"
        engine = create_sqlite_engine(db_path)
        init_database(engine)
        session_factory = create_session_factory(engine)

        dl_repo = SqlDownloadRepository(session_factory)
        seg_repo = SqlSegmentRepository(session_factory, tmp_path / ".pyidm_temp")
        manifest_storage = JsonManifestStorage(tmp_path / ".pyidm_temp")

        payload_len = len(MockHttpHandler.payload)
        orphan_id = create_download_id()
        temp_dir = manifest_storage.get_manifest_path(orphan_id).parent
        temp_dir.mkdir(parents=True, exist_ok=True)
        seg_file = temp_dir / "segment_000.part"
        seg_file.write_bytes(MockHttpHandler.payload)

        from datetime import UTC, datetime

        from app.infrastructure.filesystem.manifest_storage import (
            DownloadManifest,
            SegmentRecord,
        )

        manifest = DownloadManifest(
            download_id=str(orphan_id),
            total_size=payload_len,
            strategy=DownloadStrategy.SINGLE_STREAM.value,
            etag=None,
            last_modified=None,
            created_at=datetime.now(UTC).isoformat(),
            segments=[
                SegmentRecord(
                    id=str(create_segment_id()),
                    segment_index=0,
                    start_byte=0,
                    end_byte=payload_len - 1,
                    downloaded_bytes=payload_len,
                    status=SegmentStatus.COMPLETED.value,
                    temp_file_path=str(seg_file),
                ),
            ],
        )
        manifest_storage.save(manifest)

        recovery = RecoveryManager(dl_repo, seg_repo, manifest_storage)
        candidates = recovery.scan_orphaned_temp_dirs()

        assert len(candidates) == 1
        recovered = candidates[0].download
        assert recovered.status == DownloadStatus.FAILED
        assert recovered.error_message is not None

        # User supplies the real URL via Refresh Link, then resumes. Also fix up
        # the placeholder destination (a real "Refresh Link" flow would prompt
        # for this too) so the test doesn't write into the repo's cwd.
        recovered.refresh_link(DownloadUrl.parse(server.url))
        recovered.destination_directory = tmp_path
        recovered.filename = "recovered.bin"
        dl_repo.save(recovered)

        http_client = HttpStreamClient()
        orchestrator = DownloadOrchestrator(
            download=recovered,
            download_repo=dl_repo,
            segment_repo=seg_repo,
            manifest_storage=manifest_storage,
            http_client=http_client,
        )
        result = orchestrator.run()

        assert result is True
        # mypy narrows recovered.status to Literal[FAILED] from the assertion
        # above and (incorrectly) treats it as still true after orchestrator.run()
        # mutates it in place; comparing .value sidesteps that false positive.
        assert recovered.status.value == DownloadStatus.COMPLETED.value
        assert recovered.final_path.read_bytes() == MockHttpHandler.payload

        http_client.close()
    finally:
        server.stop()


@pytest.mark.parametrize(
    "temp_dir_name",
    [
        ".pyidm_hls_temp/{id}",
        ".pyidm_dash_temp/{id}",
        ".pyidm_dash_{id}",
        ".pyidm_mux_{id}",
        ".pyidm_youtube_{id}",
    ],
)
def test_scan_orphaned_temp_dirs_finds_media_backend_temp_dir_via_registry(
    tmp_path: Path, temp_dir_name: str
) -> None:
    """ENGINE-07 follow-up: the 4 specialized backends keep their temp dirs
    beside each download's own destination directory rather than under the
    engine's central temp dir, so they can't be found by the plain directory
    walk `scan_orphaned_temp_dirs()` already does for the standard engine.
    `DownloadOrchestrator` leaves a breadcrumb (download_id -> destination
    dir) for exactly this case; this proves the scan can follow it to each
    of the 5 known temp-dir shapes."""
    from app.engine.recovery import media_backend_registry

    db_path = tmp_path / "test.db"
    engine = create_sqlite_engine(db_path)
    init_database(engine)
    session_factory = create_session_factory(engine)

    dl_repo = SqlDownloadRepository(session_factory)
    seg_repo = SqlSegmentRepository(session_factory, tmp_path / ".pyidm_temp")
    manifest_storage = JsonManifestStorage(tmp_path / ".pyidm_temp")

    orphan_id = create_download_id()
    destination_dir = tmp_path / "Downloads"
    backend_temp_dir = destination_dir / temp_dir_name.format(id=orphan_id)
    backend_temp_dir.mkdir(parents=True)
    (backend_temp_dir / "placeholder.part").write_bytes(b"partial data")

    media_backend_registry.register(manifest_storage.temp_base_dir, orphan_id, destination_dir)

    recovery = RecoveryManager(dl_repo, seg_repo, manifest_storage)
    candidates = recovery.scan_orphaned_temp_dirs()

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.download.id == orphan_id
    assert candidate.download.status == DownloadStatus.FAILED
    assert candidate.download.destination_directory == destination_dir
    assert candidate.download.error_message is not None
    assert "Refresh Link" in candidate.download.error_message
    assert dl_repo.get_by_id(orphan_id) is not None

    # Breadcrumb is pruned once it's been turned into a real DB row.
    assert media_backend_registry.load_all(manifest_storage.temp_base_dir) == {}

    # The already-downloaded data is left in place, untouched.
    assert (backend_temp_dir / "placeholder.part").read_bytes() == b"partial data"


def test_scan_orphaned_temp_dirs_skips_registry_entry_when_db_row_still_exists(
    tmp_path: Path,
) -> None:
    """A breadcrumb is harmless once the download's real DB row is intact
    again (e.g. it was never actually lost, or scan_and_reconcile() already
    handled it) -- it must not be reconstructed a second time."""
    from app.engine.recovery import media_backend_registry

    db_path = tmp_path / "test.db"
    engine = create_sqlite_engine(db_path)
    init_database(engine)
    session_factory = create_session_factory(engine)

    dl_repo = SqlDownloadRepository(session_factory)
    seg_repo = SqlSegmentRepository(session_factory, tmp_path / ".pyidm_temp")
    manifest_storage = JsonManifestStorage(tmp_path / ".pyidm_temp")

    destination_dir = tmp_path / "Downloads"
    dl = Download(
        id=create_download_id(),
        url=DownloadUrl.parse("http://example.com/playlist.m3u8"),
        destination_directory=destination_dir,
        filename="still_tracked.mp4",
        status=DownloadStatus.DOWNLOADING,
    )
    dl_repo.save(dl)

    backend_temp_dir = destination_dir / ".pyidm_hls_temp" / str(dl.id)
    backend_temp_dir.mkdir(parents=True)
    media_backend_registry.register(manifest_storage.temp_base_dir, dl.id, destination_dir)

    recovery = RecoveryManager(dl_repo, seg_repo, manifest_storage)
    candidates = recovery.scan_orphaned_temp_dirs()

    assert candidates == []
    assert media_backend_registry.load_all(manifest_storage.temp_base_dir) == {}


def test_scan_orphaned_temp_dirs_prunes_stale_registry_entry_when_temp_dir_already_gone(
    tmp_path: Path,
) -> None:
    """A breadcrumb can outlive the temp dir it points at (e.g. the backend
    already cleaned up after a normal completion/cancel before the
    orchestrator pruned the entry) -- the scan must clean it up quietly
    rather than fabricate a download for data that no longer exists."""
    from app.engine.recovery import media_backend_registry

    db_path = tmp_path / "test.db"
    engine = create_sqlite_engine(db_path)
    init_database(engine)
    session_factory = create_session_factory(engine)

    dl_repo = SqlDownloadRepository(session_factory)
    seg_repo = SqlSegmentRepository(session_factory, tmp_path / ".pyidm_temp")
    manifest_storage = JsonManifestStorage(tmp_path / ".pyidm_temp")

    orphan_id = create_download_id()
    destination_dir = tmp_path / "Downloads"
    destination_dir.mkdir(parents=True)
    media_backend_registry.register(manifest_storage.temp_base_dir, orphan_id, destination_dir)

    recovery = RecoveryManager(dl_repo, seg_repo, manifest_storage)
    candidates = recovery.scan_orphaned_temp_dirs()

    assert candidates == []
    assert dl_repo.get_by_id(orphan_id) is None
    assert media_backend_registry.load_all(manifest_storage.temp_base_dir) == {}


def test_full_crash_recovery_resumes_hls_download_from_partial_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: a real orchestrator run against a real HLSBackend writes
    its own breadcrumb and pauses mid-flight; simulating a total DB-row loss
    (not just a crash mid-status-update, which scan_and_reconcile() already
    covers) still lets scan_orphaned_temp_dirs() find it, and Refresh Link +
    Resume picks the already-fetched segments back up from disk rather than
    re-fetching everything."""
    from app.engine.backends.ffmpeg_runner import FFmpegRunner
    from app.engine.downloader.orchestrator import DownloadOrchestrator
    from app.engine.recovery import media_backend_registry
    from tests.fixtures.mock_media_server import MockMediaServer

    vod_playlist = b"""#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:2
#EXTINF:2.0,
/seg0.ts
#EXTINF:2.0,
/seg1.ts
#EXTINF:2.0,
/seg2.ts
#EXT-X-ENDLIST
"""
    server = MockMediaServer(
        {
            "/playlist.m3u8": vod_playlist,
            "/seg0.ts": b"TS0" * 10,
            "/seg1.ts": b"TS1" * 10,
            "/seg2.ts": b"TS2" * 10,
        }
    )
    server.start()
    try:
        db_path = tmp_path / "test.db"
        engine = create_sqlite_engine(db_path)
        init_database(engine)
        session_factory = create_session_factory(engine)
        dl_repo = SqlDownloadRepository(session_factory)
        seg_repo = SqlSegmentRepository(session_factory, tmp_path / ".pyidm_temp")
        manifest_storage = JsonManifestStorage(tmp_path / ".pyidm_temp")

        destination_dir = tmp_path / "Downloads"
        download = Download(
            id=create_download_id(),
            url=DownloadUrl.parse(server.url + "/playlist.m3u8"),
            destination_directory=destination_dir,
            filename="hls_crash.mp4",
        )
        dl_repo.save(download)

        http_client = HttpStreamClient()
        orchestrator = DownloadOrchestrator(
            download=download,
            download_repo=dl_repo,
            segment_repo=seg_repo,
            manifest_storage=manifest_storage,
            http_client=http_client,
        )

        t = threading.Thread(target=orchestrator.run)
        t.start()
        orchestrator.request_pause()
        t.join(timeout=5.0)
        http_client.close()

        # The orchestrator must have left a breadcrumb while the backend ran.
        assert media_backend_registry.load_all(manifest_storage.temp_base_dir) == {
            str(download.id): destination_dir
        }

        # Simulate total DB-row loss -- worse than a plain crash, where the
        # row (and its status) would still be there for scan_and_reconcile().
        dl_repo.delete(download.id)
        assert dl_repo.get_by_id(download.id) is None

        recovery = RecoveryManager(dl_repo, seg_repo, manifest_storage)
        candidates = recovery.scan_orphaned_temp_dirs()

        assert len(candidates) == 1
        recovered = candidates[0].download
        assert recovered.id == download.id
        status_after_scan = recovered.status
        assert status_after_scan == DownloadStatus.FAILED
        assert recovered.destination_directory == destination_dir

        # User supplies the real playlist URL via Refresh Link, then resumes.
        recovered.refresh_link(DownloadUrl.parse(server.url + "/playlist.m3u8"))
        dl_repo.save(recovered)

        def fake_concat(
            _filelist_path: Path,
            output_path: Path,
            _cancel_event: threading.Event | None = None,
        ) -> bool:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(b"concatenated-output")
            return True

        monkeypatch.setattr(FFmpegRunner, "concat", staticmethod(fake_concat))

        http_client2 = HttpStreamClient()
        resumed = DownloadOrchestrator(
            download=recovered,
            download_repo=dl_repo,
            segment_repo=seg_repo,
            manifest_storage=manifest_storage,
            http_client=http_client2,
        )
        result = resumed.run()

        assert result is True
        assert recovered.status == DownloadStatus.COMPLETED
        assert recovered.final_path.read_bytes() == b"concatenated-output"

        http_client2.close()
    finally:
        server.stop()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
