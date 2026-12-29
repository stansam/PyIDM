"""Integration tests for SQLite persistence, WAL mode, and repository CRUD."""

import sqlite3
from pathlib import Path

from sqlalchemy import inspect

from app.domain.downloads.entities.download import Download
from app.domain.downloads.entities.segment import DownloadSegment
from app.domain.downloads.enums.category import DownloadCategory
from app.domain.downloads.enums.download_status import DownloadStatus
from app.domain.downloads.value_objects.byte_range import ByteRange
from app.domain.downloads.value_objects.ids import (
    create_download_id,
    create_segment_id,
    parse_download_id,
)
from app.domain.downloads.value_objects.retry_policy import RetryPolicy
from app.domain.downloads.value_objects.url import DownloadUrl
from app.infrastructure.persistence.database import (
    create_session_factory,
    create_sqlite_engine,
    init_database,
)
from app.infrastructure.persistence.repositories import (
    SqlDownloadRepository,
    SqlSegmentRepository,
)


def test_sqlite_persistence_crud(tmp_path: Path) -> None:
    db_file = tmp_path / "test_pyidm.db"
    engine = create_sqlite_engine(db_file)
    init_database(engine)
    session_factory = create_session_factory(engine)

    dl_repo = SqlDownloadRepository(session_factory)
    seg_repo = SqlSegmentRepository(session_factory, tmp_path / ".pyidm_temp")

    # 1. Save Download
    dl_id = create_download_id()
    download = Download(
        id=dl_id,
        url=DownloadUrl.parse("https://example.com/ubuntu-desktop.iso"),
        destination_directory=tmp_path,
        filename="ubuntu-desktop.iso",
        total_size=4_000_000_000,
        category=DownloadCategory.ARCHIVES,
    )
    dl_repo.save(download)

    # 2. Retrieve Download
    fetched = dl_repo.get_by_id(dl_id)
    assert fetched is not None
    assert fetched.id == dl_id
    assert fetched.filename == "ubuntu-desktop.iso"
    assert fetched.total_size == 4_000_000_000
    assert fetched.status == DownloadStatus.PENDING

    # 3. Add Segments
    seg1 = DownloadSegment(
        id=create_segment_id(),
        download_id=dl_id,
        segment_index=0,
        byte_range=ByteRange(start=0, end=1_999_999_999),
        downloaded_bytes=500_000,
    )
    seg2 = DownloadSegment(
        id=create_segment_id(),
        download_id=dl_id,
        segment_index=1,
        byte_range=ByteRange(start=2_000_000_000, end=3_999_999_999),
        downloaded_bytes=0,
    )
    seg_repo.save_all([seg1, seg2])

    # 4. Fetch Segments
    segments = seg_repo.get_by_download_id(dl_id)
    assert len(segments) == 2
    assert segments[0].downloaded_bytes == 500_000
    assert segments[1].downloaded_bytes == 0

    # 5. Update Status
    dl_repo.update_status(dl_id, DownloadStatus.DOWNLOADING)
    updated = dl_repo.get_by_id(dl_id)
    assert updated is not None
    assert updated.status == DownloadStatus.DOWNLOADING

    # Active downloads query
    active = dl_repo.get_active()
    assert len(active) == 1
    assert active[0].id == dl_id

    # 6. Update Segment
    seg1.record_progress(500_000)
    seg_repo.update_segment(seg1)
    segs_after = seg_repo.get_by_download_id(dl_id)
    assert segs_after[0].downloaded_bytes == 1_000_000

    # 7. Delete Download and Cascade
    dl_repo.delete(dl_id)
    assert dl_repo.get_by_id(dl_id) is None
    # Verify segments cascade deleted
    assert len(seg_repo.get_by_download_id(dl_id)) == 0


def test_update_segment_persists_temp_file_path(tmp_path: Path) -> None:
    """STORE-03: update_segment()/update_segments_batch() must persist temp_file_path,
    not just downloaded_bytes/status/retry_count, or manifest-reconciliation logic that
    depends on it silently loses the value on the next load."""
    db_file = tmp_path / "test_pyidm.db"
    engine = create_sqlite_engine(db_file)
    init_database(engine)
    session_factory = create_session_factory(engine)

    temp_base_dir = tmp_path / ".pyidm_temp"
    seg_repo = SqlSegmentRepository(session_factory, temp_base_dir)

    dl_id = create_download_id()
    download = Download(
        id=dl_id,
        url=DownloadUrl.parse("https://example.com/file.bin"),
        destination_directory=tmp_path,
        filename="file.bin",
    )
    SqlDownloadRepository(session_factory).save(download)

    seg = DownloadSegment(
        id=create_segment_id(),
        download_id=dl_id,
        segment_index=0,
        byte_range=ByteRange(start=0, end=999),
    )
    seg_repo.save_all([seg])
    assert seg_repo.get_by_download_id(dl_id)[0].temp_file_path is None

    part_dir = temp_base_dir / str(dl_id)
    part_dir.mkdir(parents=True, exist_ok=True)
    part_path = part_dir / "segment_000.part"
    part_path.touch()

    seg.temp_file_path = part_path
    seg_repo.update_segment(seg)
    refetched = seg_repo.get_by_download_id(dl_id)[0]
    assert refetched.temp_file_path == part_path

    # Same contract for the batch update path.
    other_path = part_dir / "segment_000_batch.part"
    other_path.touch()
    seg.temp_file_path = other_path
    seg_repo.update_segments_batch([seg])
    refetched_batch = seg_repo.get_by_download_id(dl_id)[0]
    assert refetched_batch.temp_file_path == other_path


def test_download_rich_metadata_survives_save_and_reload(tmp_path: Path) -> None:
    """F1: media_type/variant/companion_audio_url/is_live/codecs/expected_checksum/
    checksum_algo/retry_policy must survive a real save-then-reload cycle through
    the repository, not just the in-memory mapper. Every real download goes through
    at least one such cycle (queue_manager.tick(), download_manager.start_download())
    before the orchestrator uses these fields."""
    db_file = tmp_path / "test_pyidm.db"
    engine = create_sqlite_engine(db_file)
    init_database(engine)
    session_factory = create_session_factory(engine)
    dl_repo = SqlDownloadRepository(session_factory)

    dl_id = create_download_id()
    download = Download(
        id=dl_id,
        url=DownloadUrl.parse("https://example.com/stream.m3u8"),
        destination_directory=tmp_path,
        filename="stream.mp4",
        retry_policy=RetryPolicy(max_attempts=7, jitter=False),
        media_type="video/mp4",
        variant={"height": 720, "label": "720p"},
        companion_audio_url="https://example.com/audio.m4a",
        is_live=True,
        codecs="avc1.4d401f,mp4a.40.2",
        expected_checksum="cafebabe" * 8,
        checksum_algo="sha256",
    )
    dl_repo.save(download)

    # Reload via a fresh repository call, exactly as the orchestrator does after
    # queue_manager/download_manager re-fetch from the DB.
    reloaded = dl_repo.get_by_id(dl_id)
    assert reloaded is not None
    assert reloaded.media_type == "video/mp4"
    assert reloaded.variant == {"height": 720, "label": "720p"}
    assert reloaded.companion_audio_url == "https://example.com/audio.m4a"
    assert reloaded.is_live is True
    assert reloaded.codecs == "avc1.4d401f,mp4a.40.2"
    assert reloaded.expected_checksum == "cafebabe" * 8
    assert reloaded.checksum_algo == "sha256"
    assert reloaded.retry_policy == RetryPolicy(max_attempts=7, jitter=False)


def test_startup_migration_adds_missing_columns_to_pre_existing_database(
    tmp_path: Path,
) -> None:
    """F1a: init_database() must migrate a pre-existing SQLite file that predates
    the 8 new `downloads` columns, without disturbing existing rows, and must be
    safe to run again afterward (idempotent)."""
    db_file = tmp_path / "old_schema.db"
    pre_existing_id = str(create_download_id())

    # Build a `downloads` table matching the pre-F1 schema (no media_type, variant,
    # companion_audio_url, is_live, codecs, expected_checksum, checksum_algo,
    # retry_policy columns) and seed it with a row, exactly as an existing user's
    # on-disk database would look before upgrading.
    raw_conn = sqlite3.connect(str(db_file))
    try:
        raw_conn.execute(
            """
            CREATE TABLE downloads (
                id TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                destination_directory TEXT NOT NULL,
                filename TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                strategy TEXT,
                total_size INTEGER DEFAULT -1,
                downloaded_bytes INTEGER DEFAULT 0,
                connection_count INTEGER DEFAULT 4,
                priority INTEGER DEFAULT 2,
                category TEXT DEFAULT 'OTHER',
                queue_id TEXT,
                etag TEXT,
                last_modified TEXT,
                content_type TEXT,
                custom_headers TEXT,
                error_message TEXT,
                error_category TEXT,
                speed_limit_bps INTEGER,
                created_at INTEGER NOT NULL,
                started_at INTEGER,
                completed_at INTEGER
            )
            """
        )
        raw_conn.execute(
            """
            INSERT INTO downloads (
                id, url, destination_directory, filename, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (pre_existing_id, "https://example.com/old.bin", "/tmp", "old.bin", "COMPLETED", 1000),
        )
        raw_conn.commit()
    finally:
        raw_conn.close()

    engine = create_sqlite_engine(db_file)

    # Run the real startup path twice: once to migrate the old schema, once more
    # to prove the migration is idempotent against an already-migrated database.
    init_database(engine)
    init_database(engine)

    inspector = inspect(engine)
    columns = {column["name"] for column in inspector.get_columns("downloads")}
    for new_column in (
        "media_type",
        "variant",
        "companion_audio_url",
        "is_live",
        "codecs",
        "expected_checksum",
        "checksum_algo",
        "retry_policy",
    ):
        assert new_column in columns, f"migration did not add {new_column}"

    # The pre-existing row must be untouched, and the new columns must read back
    # as safe defaults (NULL, or False for is_live) rather than erroring.
    session_factory = create_session_factory(engine)
    dl_repo = SqlDownloadRepository(session_factory)
    migrated = dl_repo.get_by_id(parse_download_id(pre_existing_id))
    assert migrated is not None
    assert migrated.url.raw == "https://example.com/old.bin"
    assert migrated.filename == "old.bin"
    assert migrated.status.value == "COMPLETED"
    assert migrated.media_type is None
    assert migrated.variant is None
    assert migrated.companion_audio_url is None
    assert migrated.is_live is False
    assert migrated.codecs is None
    assert migrated.expected_checksum is None
    assert migrated.checksum_algo is None
    assert migrated.retry_policy == RetryPolicy()
