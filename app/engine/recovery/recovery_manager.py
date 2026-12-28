"""Startup recovery manager reconciling SQLite state with filesystem manifests."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from app.domain.downloads.entities.download import Download
from app.domain.downloads.entities.segment import DownloadSegment
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.interfaces.repositories import (
    DownloadRepository,
    SegmentRepository,
)
from app.domain.downloads.value_objects.ids import DownloadId
from app.infrastructure.filesystem.manifest_storage import DownloadManifest, JsonManifestStorage

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RecoveryCandidate:
    """Represents an unfinished download discovered upon application startup."""

    download: Download
    is_recoverable: bool
    reconciled_bytes: int
    reason: str


class RecoveryManager:
    """Detects and reconciles interrupted downloads after an application crash or restart."""

    def __init__(
        self,
        download_repo: DownloadRepository,
        segment_repo: SegmentRepository,
        manifest_storage: JsonManifestStorage,
    ) -> None:
        self._download_repo = download_repo
        self._segment_repo = segment_repo
        self._manifest_storage = manifest_storage

    def scan_and_reconcile(self) -> list[RecoveryCandidate]:
        """Scan active/interrupted downloads and reconcile disk bytes against database."""
        active_downloads = self._download_repo.get_active()
        candidates: list[RecoveryCandidate] = []

        for dl in active_downloads:
            manifest = self._manifest_storage.load(dl.id)
            segments = self._segment_repo.get_by_download_id(dl.id)

            if not segments:
                # No segments recorded, reset to PENDING
                dl.downloaded_bytes = 0
                dl.set_status(DownloadStatus.PENDING)
                self._download_repo.save(dl)
                candidates.append(
                    RecoveryCandidate(
                        download=dl,
                        is_recoverable=True,
                        reconciled_bytes=0,
                        reason="No segments saved, reset to PENDING",
                    )
                )
                continue

            # Use manifest to verify segment file locations and detect discrepancies
            if manifest:
                self._reconcile_with_manifest(dl, segments, manifest)

            # Verify actual segment file sizes on disk
            reconciled_total = 0
            all_parts_valid = True

            for seg in segments:
                if seg.temp_file_path and seg.temp_file_path.exists():
                    actual_disk_size = seg.temp_file_path.stat().st_size
                    # Clamp downloaded bytes to actual size on disk to prevent forward corruption
                    seg.downloaded_bytes = min(actual_disk_size, seg.byte_range.length)
                    reconciled_total += seg.downloaded_bytes
                    self._segment_repo.update_segment(seg)
                else:
                    seg.downloaded_bytes = 0
                    all_parts_valid = False
                    self._segment_repo.update_segment(seg)

            dl.downloaded_bytes = reconciled_total
            dl.recover_to_paused()
            self._download_repo.save(dl)

            candidates.append(
                RecoveryCandidate(
                    download=dl,
                    is_recoverable=all_parts_valid or reconciled_total > 0,
                    reconciled_bytes=reconciled_total,
                    reason="Reconciled disk bytes and restored to PAUSED state",
                )
            )

        return candidates

    def _reconcile_with_manifest(
        self, dl: Download, segments: list[DownloadSegment], manifest: DownloadManifest
    ) -> None:
        """Cross-reference manifest segments with DB segments and detect discrepancies."""
        manifest_segments = {s.segment_index: s for s in manifest.segments}
        db_segments = {s.segment_index: s for s in segments}

        # Check for segments in manifest but not in DB
        for idx in manifest_segments:
            if idx not in db_segments:
                logger.warning(
                    f"Download {dl.id}: Segment {idx} in manifest but not in DB"
                )

        # Check for segments in DB but not in manifest
        for idx, dseg in db_segments.items():
            if idx not in manifest_segments:
                logger.warning(
                    f"Download {dl.id}: Segment {idx} in DB but not in manifest"
                )
            else:
                mseg = manifest_segments[idx]
                # Verify temp_file_path matches
                if mseg.temp_file_path and not dseg.temp_file_path:
                    # Use manifest's temp_file_path if DB is missing it
                    dseg.temp_file_path = Path(mseg.temp_file_path)
                    logger.info(
                        f"Download {dl.id}: Restored temp_file_path for segment {idx} from manifest"
                    )
                elif mseg.temp_file_path and dseg.temp_file_path:
                    if Path(mseg.temp_file_path) != dseg.temp_file_path:
                        logger.warning(
                            f"Download {dl.id}: Segment {idx} temp_file_path mismatch: "
                            f"DB={dseg.temp_file_path}, manifest={mseg.temp_file_path}"
                        )
                        # Prefer manifest path if DB path doesn't exist
                        if not dseg.temp_file_path.exists() and Path(mseg.temp_file_path).exists():
                            dseg.temp_file_path = Path(mseg.temp_file_path)
                            logger.info(
                                f"Download {dl.id}: Using manifest temp_file_path for segment {idx}"
                            )

                # Cross-check downloaded_bytes
                if mseg.downloaded_bytes != dseg.downloaded_bytes:
                    logger.warning(
                        f"Download {dl.id}: Segment {idx} downloaded_bytes mismatch: "
                        f"DB={dseg.downloaded_bytes}, manifest={mseg.downloaded_bytes}"
                    )
                    # Use the smaller value to be safe (prevent forward corruption)
                    dseg.downloaded_bytes = min(mseg.downloaded_bytes, dseg.downloaded_bytes)

                # Cross-check status
                if mseg.status != dseg.status.value:
                    logger.warning(
                        f"Download {dl.id}: Segment {idx} status mismatch: "
                        f"DB={dseg.status.value}, manifest={mseg.status}"
                    )

    def scan_orphaned_temp_dirs(self) -> list[RecoveryCandidate]:
        """Scan filesystem for temp dirs without DB records and reconstruct downloads."""
        candidates: list[RecoveryCandidate] = []
        if not self._manifest_storage._temp_base_dir.exists():
            return candidates

        for temp_dir in self._manifest_storage._temp_base_dir.iterdir():
            if not temp_dir.is_dir():
                continue

            # Check if download exists in DB
            try:
                from app.domain.downloads.value_objects.ids import parse_download_id
                download_id = parse_download_id(temp_dir.name)
                existing = self._download_repo.get_by_id(download_id)
                if existing:
                    continue  # Already handled by get_active()
            except ValueError:
                continue  # Not a valid UUID

            # Load manifest
            manifest = self._manifest_storage.load(parse_download_id(temp_dir.name))
            if not manifest:
                logger.warning(f"Orphaned temp dir {temp_dir.name} has no valid manifest, skipping")
                continue

            # Reconstruct download from manifest
            try:
                candidate = self._reconstruct_from_manifest(manifest)
                if candidate:
                    candidates.append(candidate)
            except Exception as e:
                logger.error(f"Failed to reconstruct download from manifest {temp_dir.name}: {e}")

        candidates.extend(self._scan_media_backend_orphans())
        return candidates

    def _scan_media_backend_orphans(self) -> list[RecoveryCandidate]:
        """Find orphaned HLS/DASH/Mux/YouTube temp dirs via the breadcrumb registry.

        These backends keep their temp dirs beside each download's own
        destination directory rather than under `self._manifest_storage`'s
        central temp dir, so they can't be found by the plain directory walk
        above; `DownloadOrchestrator` records a pointer to each one's
        destination directory for exactly this case.
        """
        from app.domain.downloads.value_objects.ids import parse_download_id
        from app.engine.recovery import media_backend_registry

        candidates: list[RecoveryCandidate] = []
        registry = media_backend_registry.load_all(self._manifest_storage.temp_base_dir)

        for id_str, destination_dir in registry.items():
            try:
                download_id = parse_download_id(id_str)
            except ValueError:
                continue

            if self._download_repo.get_by_id(download_id):
                # Already handled by get_active()/scan_and_reconcile(); prune
                # the now-redundant breadcrumb.
                media_backend_registry.unregister(self._manifest_storage.temp_base_dir, download_id)
                continue

            found_temp_dir = self._find_media_backend_temp_dir(destination_dir, id_str)
            if found_temp_dir is None:
                # Backend already cleaned up after itself (completed/cancelled
                # normally) without the orchestrator having a chance to prune
                # the breadcrumb, or the dir was removed by hand.
                media_backend_registry.unregister(self._manifest_storage.temp_base_dir, download_id)
                continue

            try:
                candidate = self._reconstruct_media_backend_orphan(
                    download_id, destination_dir, found_temp_dir
                )
                candidates.append(candidate)
                media_backend_registry.unregister(self._manifest_storage.temp_base_dir, download_id)
            except Exception as e:
                logger.error(f"Failed to reconstruct media-backend orphan {id_str}: {e}")

        return candidates

    @staticmethod
    def _find_media_backend_temp_dir(destination_dir: Path, download_id_str: str) -> Path | None:
        """Return whichever of the known HLS/DASH/Mux/YouTube temp-dir shapes exists."""
        candidates = (
            destination_dir / ".pyidm_hls_temp" / download_id_str,
            destination_dir / ".pyidm_dash_temp" / download_id_str,
            destination_dir / f".pyidm_dash_{download_id_str}",
            destination_dir / f".pyidm_mux_{download_id_str}",
            destination_dir / f".pyidm_youtube_{download_id_str}",
        )
        for candidate in candidates:
            if candidate.exists():
                return candidate
        return None

    def _reconstruct_media_backend_orphan(
        self, download_id: DownloadId, destination_dir: Path, found_temp_dir: Path
    ) -> RecoveryCandidate:
        """Land an orphaned HLS/DASH/Mux/YouTube temp dir in FAILED with Refresh Link.

        Unlike `_reconstruct_from_manifest`'s standard-engine case, none of
        these backends persist enough (filename, companion-audio URL, DASH
        variant, custom headers) to safely reconstruct a resumable download
        even when a source URL happens to be known (HLS/DASH manifests do
        record their playlist/MPD URL) -- so this is treated uniformly with
        Mux/YouTube (which record no URL at all) rather than guessing.
        Already-fetched segment/partial data is left on disk untouched: once
        the user supplies the real link, a normal resume targets this same
        `download_id` and destination directory, and the backend picks the
        partial data back up on its own.
        """
        from datetime import UTC, datetime

        from app.domain.downloads.enums.failure_category import FailureCategory
        from app.domain.downloads.value_objects.url import DownloadUrl

        created_at = datetime.fromtimestamp(found_temp_dir.stat().st_ctime, tz=UTC)

        dl = Download(
            id=download_id,
            url=DownloadUrl.parse("http://example.com/placeholder"),
            destination_directory=destination_dir,
            filename=f"recovered_{download_id}",
            status=DownloadStatus.FAILED,
            created_at=created_at,
            error_message=(
                "Recovered after a crash; this was a streaming (HLS/DASH/muxed/YouTube) "
                "download and its original URL could not be determined — use Refresh Link "
                "to resume. Already-downloaded data was left in place."
            ),
            error_category=FailureCategory.UNKNOWN,
        )
        self._download_repo.save(dl)

        return RecoveryCandidate(
            download=dl,
            is_recoverable=True,
            reconciled_bytes=0,
            reason=(
                f"Found orphaned media-backend temp dir at {found_temp_dir}; landed in FAILED "
                "since the original URL is unknown — use Refresh Link to resume"
            ),
        )

    def _reconstruct_from_manifest(self, manifest: DownloadManifest) -> RecoveryCandidate | None:
        """Reconstruct a Download entity and its segments from a manifest."""
        from datetime import datetime
        from pathlib import Path

        from app.domain.downloads.entities.download import Download
        from app.domain.downloads.entities.segment import DownloadSegment
        from app.domain.downloads.enums.download_status import DownloadStatus
        from app.domain.downloads.enums.failure_category import FailureCategory
        from app.domain.downloads.enums.segment_status import SegmentStatus
        from app.domain.downloads.enums.strategy import DownloadStrategy
        from app.domain.downloads.value_objects.byte_range import ByteRange
        from app.domain.downloads.value_objects.ids import parse_download_id, parse_segment_id
        from app.domain.downloads.value_objects.url import DownloadUrl

        download_id = parse_download_id(manifest.download_id)

        # We have no way to recover the original source URL from an orphaned
        # temp dir + manifest alone, so this can never safely auto-resume: land
        # it in FAILED with a clear message rather than PENDING with a bogus
        # placeholder URL, which would otherwise silently fetch a real (if
        # useless) page from example.com on an unattended resume. The user can
        # use the existing "Refresh Link" action (Download.refresh_link()) to
        # supply the real URL and continue from the recovered bytes.
        dl = Download(
            id=download_id,
            url=DownloadUrl.parse("http://example.com/placeholder"),  # Placeholder URL
            destination_directory=Path("."),  # Placeholder
            filename=manifest.download_id,  # Placeholder
            status=DownloadStatus.FAILED,
            strategy=DownloadStrategy(manifest.strategy) if manifest.strategy else None,
            total_size=manifest.total_size,
            downloaded_bytes=0,
            etag=manifest.etag,
            last_modified=manifest.last_modified,
            created_at=datetime.fromisoformat(manifest.created_at.replace("Z", "+00:00")),
            error_message=(
                "Recovered after a crash; original URL could not be determined "
                "— use Refresh Link to resume."
            ),
            error_category=FailureCategory.UNKNOWN,
        )

        # Create Segment entities
        segments = []
        reconciled_total = 0
        all_parts_valid = True

        for mseg in manifest.segments:
            byte_range = ByteRange(start=mseg.start_byte, end=mseg.end_byte)
            seg_id = parse_segment_id(mseg.id)
            seg = DownloadSegment(
                id=seg_id,
                download_id=download_id,
                segment_index=mseg.segment_index,
                byte_range=byte_range,
                status=SegmentStatus(mseg.status),
                downloaded_bytes=mseg.downloaded_bytes,
                temp_file_path=Path(mseg.temp_file_path) if mseg.temp_file_path else None,
            )
            segments.append(seg)

            # Verify actual file on disk
            if seg.temp_file_path and seg.temp_file_path.exists():
                actual_disk_size = seg.temp_file_path.stat().st_size
                seg.downloaded_bytes = min(actual_disk_size, seg.byte_range.length)
                reconciled_total += seg.downloaded_bytes
            else:
                seg.downloaded_bytes = 0
                all_parts_valid = False

        dl.downloaded_bytes = reconciled_total

        # Save to DB
        self._download_repo.save(dl)
        self._segment_repo.save_all(segments)

        # Update manifest with reconciled data
        for seg in segments:
            for mseg in manifest.segments:
                if mseg.segment_index == seg.segment_index:
                    mseg.downloaded_bytes = seg.downloaded_bytes
                    mseg.status = seg.status.value
                    break
        self._manifest_storage.save(manifest)

        return RecoveryCandidate(
            download=dl,
            is_recoverable=all_parts_valid or reconciled_total > 0,
            reconciled_bytes=reconciled_total,
            reason=(
                "Reconstructed from orphaned manifest and temp files; landed in FAILED "
                "since the original URL is unknown — use Refresh Link to resume"
            ),
        )
