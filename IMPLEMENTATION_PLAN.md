# PyIDM Node 6: File Assembly, Storage & Persistence - Implementation Plan

Based on the comprehensive audit report, this document provides a detailed, step-by-step implementation plan to address all identified issues. The plan is organized into 5 phases, each with specific tasks, file modifications, and acceptance criteria.

---

## Phase 1: Critical Correctness Fixes (Week 1-2)

### Task 1.1: Add Segment Completeness Validation in FileAssembler
**File:** `app/engine/assembly/file_assembler.py`
**Priority:** CRITICAL (N6-02)
**Issue:** Assembler does not validate `seg.is_complete` before assembly, allowing incomplete segments to produce corrupted output.

**Changes:**
1. Add validation loop before assembly starts to check all segments are complete
2. Raise `ValueError` with descriptive message if any segment is incomplete
3. Include segment index and expected vs actual bytes in error message

**Implementation:**
```python
# In assemble() method, after sorting segments:
for seg in sorted_segments:
    if not seg.is_complete:
        raise ValueError(
            f"Segment {seg.segment_index} is incomplete: "
            f"{seg.downloaded_bytes}/{seg.byte_range.length} bytes"
        )
```

**Acceptance Criteria:**
- [ ] Incomplete segment raises `ValueError` before any file I/O
- [ ] Error message includes segment index and byte counts
- [ ] Existing tests pass
- [ ] New test: `test_assemble_rejects_incomplete_segment`

---

### Task 1.2: Fix Recovery State Transitions
**File:** `app/engine/recovery/recovery_manager.py`
**Priority:** CRITICAL (N6-01)
**Issue:** Recovery directly assigns `dl.status = DownloadStatus.PAUSED` bypassing `transition_to()`, causing invalid state transitions for QUEUED, INSPECTING, RESUMING, VERIFYING, ASSEMBLING.

**Changes:**
1. Replace direct status assignment with `dl.transition_to(DownloadStatus.PAUSED)`
2. Handle `InvalidTransitionError` by determining correct intermediate state
3. For states that cannot transition directly to PAUSED, transition through valid path

**Implementation Strategy:**
```python
# Instead of: dl.status = DownloadStatus.PAUSED
try:
    dl.transition_to(DownloadStatus.PAUSED)
except InvalidTransitionError:
    # Determine valid path based on current state
    if dl.status in (DownloadStatus.QUEUED, DownloadStatus.INSPECTING):
        dl.transition_to(DownloadStatus.PENDING)  # Valid from QUEUED/INSPECTING
    elif dl.status == DownloadStatus.RESUMING:
        dl.transition_to(DownloadStatus.DOWNLOADING)  # Valid from RESUMING
        dl.transition_to(DownloadStatus.PAUSING)
        dl.transition_to(DownloadStatus.PAUSED)
    elif dl.status == DownloadStatus.VERIFYING:
        dl.transition_to(DownloadStatus.ASSEMBLING)  # Valid from VERIFYING
        dl.transition_to(DownloadStatus.COMPLETED)  # or FAILED
        # But we want PAUSED... so maybe transition to FAILED then PENDING?
    elif dl.status == DownloadStatus.ASSEMBLING:
        # Assembly was interrupted - check if .assembling file exists
        # If complete assembly, transition to COMPLETED
        # If partial, transition to FAILED then PENDING
```

**Better Approach:** Create a recovery-specific transition method in `Download` entity:
```python
# In Download entity
def recover_to_paused(self) -> None:
    """Safely transition to PAUSED during recovery, handling all valid source states."""
    valid_paths = {
        DownloadStatus.DOWNLOADING: [DownloadStatus.PAUSING, DownloadStatus.PAUSED],
        DownloadStatus.PAUSING: [DownloadStatus.PAUSED],
        DownloadStatus.PAUSED: [],
        DownloadStatus.QUEUED: [DownloadStatus.PENDING],  # Reset to PENDING
        DownloadStatus.INSPECTING: [DownloadStatus.PENDING],  # Reset to PENDING
        DownloadStatus.RESUMING: [DownloadStatus.DOWNLOADING, DownloadStatus.PAUSING, DownloadStatus.PAUSED],
        DownloadStatus.VERIFYING: [DownloadStatus.ASSEMBLING, DownloadStatus.COMPLETED],  # Check assembly result
        DownloadStatus.ASSEMBLING: [DownloadStatus.COMPLETED],  # Check assembly result
    }
    # Implement logic to follow valid path
```

**Acceptance Criteria:**
- [ ] No `InvalidTransitionError` raised during recovery
- [ ] QUEUED/INSPECTING → PENDING (not PAUSED)
- [ ] DOWNLOADING/PAUSING → PAUSED (valid)
- [ ] RESUMING → DOWNLOADING → PAUSING → PAUSED
- [ ] VERIFYING/ASSEMBLING handled based on assembly state
- [ ] New test: `test_recovery_state_transitions_valid`

---

### Task 1.3: Add Manifest Validation on Load
**File:** `app/infrastructure/filesystem/manifest_storage.py`
**Priority:** CRITICAL (N6-03)
**Issue:** No validation on deserialized `SegmentRecord` - path traversal, negative bytes, type confusion.

**Changes:**
1. Add `validate_segment_record()` function
2. Add `validate_manifest()` function
3. Validate all fields in `load()` before constructing objects
4. Reject manifests with invalid data (return `None` with logging)

**Validation Rules:**
- `download_id`: Valid UUID format
- `total_size`: Non-negative integer
- `strategy`: Valid enum value
- `created_at`: Valid ISO format datetime
- Each `SegmentRecord`:
  - `id`: Valid UUID
  - `segment_index`: Non-negative integer
  - `start_byte`, `end_byte`: Non-negative, `start_byte <= end_byte`
  - `downloaded_bytes`: Non-negative, `<= (end_byte - start_byte + 1)`
  - `status`: Valid `SegmentStatus` enum value
  - `temp_file_path`: If present, must be within temp base directory (no path traversal)

**Implementation:**
```python
def _validate_segment_record(data: dict, temp_base_dir: Path) -> SegmentRecord:
    # Type checks
    # Range checks
    # Path traversal check: Path(temp_file_path).resolve().is_relative_to(temp_base_dir.resolve())
    return SegmentRecord(...)

def _validate_manifest(data: dict, temp_base_dir: Path) -> DownloadManifest:
    # Validate top-level fields
    # Validate each segment
    return DownloadManifest(...)
```

**Acceptance Criteria:**
- [ ] Malformed manifest returns `None` (not exception)
- [ ] Path traversal attempt (`../../../etc/passwd`) rejected
- [ ] Negative `downloaded_bytes` rejected
- [ ] Invalid UUID rejected
- [ ] Invalid status string rejected
- [ ] Valid manifest loads correctly
- [ ] New test: `test_manifest_validation_security`

---

### Task 1.4: Add Unique Constraint on Segment Index
**File:** `app/infrastructure/persistence/models.py`
**Priority:** CRITICAL (N6-04)
**Issue:** No unique constraint on `(download_id, segment_index)` allows duplicate segments.

**Changes:**
1. Add `UniqueConstraint("download_id", "segment_index", name="uq_download_segment_index")` to `DownloadSegmentModel.__table_args__`
2. Create migration script (if using Alembic) or handle schema update

**Implementation:**
```python
class DownloadSegmentModel(Base):
    # ... existing fields ...
    
    __table_args__ = (
        Index("ix_segments_download_id", "download_id"),
        CheckConstraint("start_byte <= end_byte", name="ck_segment_byte_order"),
        UniqueConstraint("download_id", "segment_index", name="uq_download_segment_index"),
    )
```

**Acceptance Criteria:**
- [ ] Duplicate segment index insert raises `IntegrityError`
- [ ] Existing data migration handled (if any duplicates exist)
- [ ] New test: `test_unique_segment_index_constraint`

---

### Task 1.5: Add CHECK Constraint on Status Column
**File:** `app/infrastructure/persistence/models.py`
**Priority:** CRITICAL (N6-11)
**Issue:** No CHECK constraint on `status` column allows invalid status strings.

**Changes:**
1. Add `CheckConstraint` for valid status values on both `DownloadModel` and `DownloadSegmentModel`

**Implementation:**
```python
# In DownloadModel.__table_args__:
CheckConstraint(
    "status IN ('PENDING', 'QUEUED', 'INSPECTING', 'DOWNLOADING', 'PAUSING', 'PAUSED', 'RESUMING', 'VERIFYING', 'ASSEMBLING', 'COMPLETED', 'FAILED', 'CANCELLED')",
    name="ck_download_status"
),

# In DownloadSegmentModel.__table_args__:
CheckConstraint(
    "status IN ('PENDING', 'DOWNLOADING', 'COMPLETED', 'FAILED')",
    name="ck_segment_status"
),
```

**Acceptance Criteria:**
- [ ] Invalid status insert raises `IntegrityError`
- [ ] Valid statuses accepted
- [ ] New test: `test_status_check_constraint`

---

## Phase 2: Crash Consistency & Recovery Hardening (Week 2-3)

### Task 2.1: Integrate Manifest in Recovery
**File:** `app/engine/recovery/recovery_manager.py`
**Priority:** HIGH (N6-05)
**Issue:** Manifest loaded but completely ignored during recovery.

**Changes:**
1. Use manifest data as additional verification source
2. Cross-reference manifest segments with DB segments
3. Detect discrepancies between manifest, DB, and disk
4. Use manifest's `temp_file_path` to locate segment files if DB path is missing

**Implementation:**
```python
def scan_and_reconcile(self) -> list[RecoveryCandidate]:
    active_downloads = self._download_repo.get_active()
    candidates = []
    
    for dl in active_downloads:
        manifest = self._manifest_storage.load(dl.id)
        segments = self._segment_repo.get_by_download_id(dl.id)
        
        # Use manifest to verify segment file locations
        if manifest:
            manifest_segments = {s.segment_index: s for s in manifest.segments}
            for seg in segments:
                if seg.segment_index in manifest_segments:
                    mseg = manifest_segments[seg.segment_index]
                    # Verify temp_file_path matches
                    if mseg.temp_file_path and not seg.temp_file_path:
                        seg.temp_file_path = Path(mseg.temp_file_path)
        
        # ... rest of reconciliation logic
```

**Acceptance Criteria:**
- [ ] Manifest data used to supplement DB records
- [ ] Discrepancies logged for investigation
- [ ] Recovery works with or without manifest
- [ ] New test: `test_recovery_uses_manifest`

---

### Task 2.2: Add Orphaned Temp Directory Scan
**File:** `app/engine/recovery/recovery_manager.py`
**Priority:** HIGH (N6-09)
**Issue:** Orphaned segment files (disk has segments, DB has no record) never recovered.

**Changes:**
1. Add `scan_orphaned_temp_dirs()` method
2. Scan `temp_base_dir` for directories not in DB
3. For each orphaned dir, load manifest and reconstruct download
4. Create DB records and register as recovery candidates

**Implementation:**
```python
def scan_orphaned_temp_dirs(self) -> list[RecoveryCandidate]:
    """Scan filesystem for temp dirs without DB records."""
    candidates = []
    if not self._manifest_storage._temp_base_dir.exists():
        return candidates
    
    for temp_dir in self._manifest_storage._temp_base_dir.iterdir():
        if not temp_dir.is_dir():
            continue
        
        # Check if download exists in DB
        try:
            download_id = DownloadId(temp_dir.name)
            existing = self._download_repo.get_by_id(download_id)
            if existing:
                continue  # Already handled by get_active()
        except ValueError:
            continue  # Not a valid UUID
        
        # Load manifest
        manifest = self._manifest_storage.load(DownloadId(temp_dir.name))
        if not manifest:
            continue
        
        # Reconstruct download from manifest
        # Create Download entity, save to DB
        # Create Segment entities, save to DB
        # Add to candidates
    
    return candidates
```

**Acceptance Criteria:**
- [ ] Orphaned temp dirs detected and recovered
- [ ] Manifest used to reconstruct download state
- [ ] No duplicate recovery for same download
- [ ] New test: `test_orphaned_temp_dir_recovery`

---

### Task 2.3: Add Incremental Progress Persistence
**File:** `app/engine/downloader/orchestrator.py`
**Priority:** HIGH (N6-06)
**Issue:** `segment_repo.save_all()` only called after all workers complete; crash loses all progress.

**Changes:**
1. Add periodic progress saving during download
2. Save segment progress every N chunks or time interval
3. Save download progress (aggregated) periodically

**Implementation:**
```python
# In orchestrator, add progress callback that saves periodically
class ProgressPersister:
    def __init__(self, segment_repo, download_repo, download, interval_chunks=10):
        self.segment_repo = segment_repo
        self.download_repo = download_repo
        self.download = download
        self.interval_chunks = interval_chunks
        self.chunks_since_save = 0
    
    def record_chunk(self, segment_id: SegmentId, bytes_written: int):
        self.chunks_since_save += 1
        if self.chunks_since_save >= self.interval_chunks:
            self.persist()
            self.chunks_since_save = 0
    
    def persist(self):
        # Save all segments
        segments = self.segment_repo.get_by_download_id(self.download.id)
        self.segment_repo.save_all(segments)
        # Save download aggregate
        self.download.downloaded_bytes = sum(s.downloaded_bytes for s in segments)
        self.download_repo.save(self.download)
```

**Acceptance Criteria:**
- [ ] Progress saved every N chunks (configurable)
- [ ] Crash during download preserves recent progress
- [ ] Performance impact minimal (batched writes)
- [ ] New test: `test_incremental_progress_persistence`

---

### Task 2.4: Update Manifest During Download
**Files:** `app/engine/downloader/orchestrator.py`, `app/infrastructure/filesystem/manifest_storage.py`
**Priority:** HIGH (N6-12)
**Issue:** Manifest created once, never updated; becomes stale immediately.

**Changes:**
1. Add `update_segment_progress()` method to `JsonManifestStorage`
2. Call manifest update after each segment progress save
3. Keep manifest in sync with DB for recovery

**Implementation:**
```python
# In JsonManifestStorage
def update_segment_progress(self, download_id: DownloadId, segment_index: int, 
                            downloaded_bytes: int, status: str) -> None:
    manifest = self.load(download_id)
    if not manifest:
        return
    
    for seg in manifest.segments:
        if seg.segment_index == segment_index:
            seg.downloaded_bytes = downloaded_bytes
            seg.status = status
            break
    
    self.save(manifest)
```

**Acceptance Criteria:**
- [ ] Manifest updated with segment progress during download
- [ ] Manifest reflects actual disk state at crash time
- [ ] Concurrent updates handled (see Task 2.5)
- [ ] New test: `test_manifest_updated_during_download`

---

### Task 2.5: Add File Locking for Manifest
**File:** `app/infrastructure/filesystem/manifest_storage.py`
**Priority:** HIGH (N6-08)
**Issue:** No file locking - concurrent `save()` calls can corrupt manifest.

**Changes:**
1. Add file locking using `fcntl` (Unix) or `msvcrt` (Windows) or `portalocker` library
2. Lock during both `save()` and `load()` operations
3. Use shared lock for reads, exclusive lock for writes

**Implementation:**
```python
import fcntl
import os

def _acquire_lock(self, path: Path, exclusive: bool = False):
    lock_path = path.with_suffix(".lock")
    lock_path.touch(exist_ok=True)
    lock_file = open(lock_path, "r+")
    if exclusive:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
    else:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH)
    return lock_file

def _release_lock(self, lock_file):
    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    lock_file.close()
```

**Acceptance Criteria:**
- [ ] Concurrent saves don't corrupt manifest
- [ ] Concurrent reads don't block each other
- [ ] Read blocked during write
- [ ] Lock released on exception
- [ ] New test: `test_manifest_concurrent_access`

---

## Phase 3: Integrity & Security Hardening (Week 3-4)

### Task 3.1: Add Checksum Verification
**Files:** `app/engine/assembly/file_assembler.py`, `app/engine/validation/download_validator.py`
**Priority:** HIGH (N6-07)
**Issue:** No integrity verification beyond file size; corrupted downloads (HTML error pages) pass if size matches.

**Changes:**
1. Add optional checksum verification in `FileAssembler.assemble()`
2. Support MD5, SHA256, or ETag-based verification
3. Integrate with `DownloadValidator` for post-assembly verification
4. Store expected checksum in manifest/DB during inspection

**Implementation:**
```python
# In FileAssembler.assemble()
def assemble(self, segments, final_destination, expected_total_size, 
             expected_checksum: str | None = None, checksum_algo: str = "sha256"):
    # ... existing assembly ...
    
    if expected_checksum:
        actual_checksum = self._compute_checksum(assembling_path, checksum_algo)
        if actual_checksum != expected_checksum:
            raise ValueError(f"Checksum mismatch: expected {expected_checksum}, got {actual_checksum}")

def _compute_checksum(self, path: Path, algo: str) -> str:
    import hashlib
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()
```

**Acceptance Criteria:**
- [ ] Checksum verification optional (backward compatible)
- [ ] Supports SHA256, MD5
- [ ] Corrupted download detected even if size matches
- [ ] ETag from HTTP response used as checksum when available
- [ ] New test: `test_checksum_verification`

---

### Task 3.2: Validate temp_file_path in Manifest/DB
**Files:** `app/infrastructure/filesystem/manifest_storage.py`, `app/infrastructure/persistence/repositories.py`
**Priority:** HIGH (N6-12 related)
**Issue:** Path traversal via `temp_file_path` - malicious manifest/DB record could reference `../../../etc/passwd`.

**Changes:**
1. Add path validation in `JsonManifestStorage.load()` (Task 1.3 covers this)
2. Add path validation in `SqlSegmentRepository.get_by_download_id()` and `save_all()`
3. Ensure `temp_file_path` is always within the designated temp directory

**Implementation:**
```python
def _validate_temp_file_path(path: Path | str, temp_base_dir: Path) -> Path:
    """Ensure path is within temp_base_dir, no traversal."""
    resolved_path = Path(path).resolve()
    resolved_base = temp_base_dir.resolve()
    
    if not resolved_path.is_relative_to(resolved_base):
        raise ValueError(f"Path traversal attempt: {path} not within {temp_base_dir}")
    
    return resolved_path
```

**Acceptance Criteria:**
- [ ] Path traversal attempts rejected in manifest load
- [ ] Path traversal attempts rejected in DB load/save
- [ ] Valid relative paths accepted
- [ ] New test: `test_path_traversal_rejection`

---

### Task 3.3: Use System Temp for .assembling File
**File:** `app/engine/assembly/file_assembler.py`
**Priority:** MEDIUM (N6-13)
**Issue:** `.assembling` file created in destination directory; fails if destination on different filesystem.

**Changes:**
1. Create `.assembling` file in system temp directory (`tempfile.gettempdir()`)
2. Use `os.replace()` which works across filesystems on modern OS
3. Or use `shutil.move()` for cross-filesystem support

**Implementation:**
```python
import tempfile
import shutil

def assemble(self, segments, final_destination, expected_total_size):
    final_destination.parent.mkdir(parents=True, exist_ok=True)
    
    # Create temp file in system temp dir
    with tempfile.NamedTemporaryFile(
        dir=tempfile.gettempdir(),
        prefix=f".{final_destination.name}.assembling.",
        delete=False
    ) as tmp:
        assembling_path = Path(tmp.name)
    
    try:
        # ... assembly logic ...
        # Use shutil.move for cross-filesystem support
        shutil.move(str(assembling_path), str(final_destination))
    except Exception:
        if assembling_path.exists():
            assembling_path.unlink(missing_ok=True)
        raise
```

**Acceptance Criteria:**
- [ ] Assembly works when destination on different filesystem
- [ ] Temp file cleaned up on error
- [ ] No leftover `.assembling` files in destination dir
- [ ] New test: `test_assemble_cross_filesystem`

---

### Task 3.4: Fix JSON Decode Silent Failure
**File:** `app/infrastructure/persistence/mappers.py`
**Priority:** MEDIUM (N6-10)
**Issue:** `custom_headers` JSON decode failure silently returns empty dict - data loss without warning.

**Changes:**
1. Log warning when JSON decode fails
2. Optionally preserve raw string for debugging
3. Don't silently discard data

**Implementation:**
```python
import logging

logger = logging.getLogger(__name__)

@staticmethod
def to_download_entity(model: DownloadModel) -> Download:
    headers_dict: dict[str, str] = {}
    if model.custom_headers:
        try:
            headers_dict = json.loads(model.custom_headers)
        except json.JSONDecodeError as e:
            logger.warning(
                f"Failed to decode custom_headers for download {model.id}: {e}. "
                f"Raw data: {model.custom_headers[:200]}"
            )
            headers_dict = {}
        except Exception as e:
            logger.warning(f"Unexpected error decoding custom_headers: {e}")
            headers_dict = {}
```

**Acceptance Criteria:**
- [ ] Warning logged on JSON decode failure
- [ ] Raw data logged (truncated) for debugging
- [ ] Download entity still created (graceful degradation)
- [ ] New test: `test_custom_headers_json_decode_failure`

---

## Phase 4: Performance & Reliability Improvements (Week 4-5)

### Task 4.1: Add Batch Segment Updates
**File:** `app/infrastructure/persistence/repositories.py`
**Priority:** MEDIUM
**Issue:** Individual `update_segment()` calls create many DB round-trips.

**Changes:**
1. Add `update_segments_batch(segments: list[DownloadSegment])` method
2. Use single transaction for multiple segment updates
3. Use `session.bulk_update_mappings()` for performance

**Implementation:**
```python
def update_segments_batch(self, segments: list[DownloadSegment]) -> None:
    with self._session_factory() as session:
        mappings = [
            {
                "id": str(seg.id),
                "downloaded_bytes": seg.downloaded_bytes,
                "status": seg.status.value,
                "retry_count": seg.retry_count,
                "completed_at": int(seg.completed_at.timestamp() * 1000) if seg.completed_at else None,
            }
            for seg in segments
        ]
        session.bulk_update_mappings(DownloadSegmentModel, mappings)
        session.commit()
```

**Acceptance Criteria:**
- [ ] Batch update reduces DB round-trips
- [ ] Single transaction for all segments
- [ ] Performance improvement measurable
- [ ] New test: `test_batch_segment_update`

---

### Task 4.2: Add Connection Pooling
**File:** `app/infrastructure/persistence/database.py`
**Priority:** LOW (N6-15)
**Issue:** `NullPool` creates new connection per session; overhead under high concurrency.

**Changes:**
1. Replace `NullPool` with `QueuePool` with `max_overflow=0`
2. Set appropriate `pool_size` based on expected concurrency
3. Ensure thread safety with `scoped_session`

**Implementation:**
```python
from sqlalchemy.pool import QueuePool

def create_sqlite_engine(db_path: Path) -> Engine:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        poolclass=QueuePool,
        pool_size=5,
        max_overflow=0,
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    configure_sqlite_pragmas(engine)
    return engine
```

**Acceptance Criteria:**
- [ ] Connections reused under load
- [ ] No connection leaks
- [ ] Thread safety maintained
- [ ] New test: `test_connection_pooling`

---

### Task 4.3: Add fsync() on Critical Writes
**Files:** `app/engine/assembly/file_assembler.py`, `app/infrastructure/filesystem/manifest_storage.py`
**Priority:** MEDIUM
**Issue:** No explicit `fsync()` - data loss on power failure.

**Changes:**
1. Add `os.fsync()` after writing `.assembling` file
2. Add `os.fsync()` after writing manifest `.tmp` file
3. Ensure file descriptor flushed before fsync

**Implementation:**
```python
# In FileAssembler.assemble()
with open(assembling_path, "wb") as outfile:
    for seg in sorted_segments:
        # ... write chunks ...
    outfile.flush()
    os.fsync(outfile.fileno())  # Force to disk

# In JsonManifestStorage.save()
with open(tmp_path, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2)
    f.flush()
    os.fsync(f.fileno())  # Force to disk
tmp_path.replace(path)
```

**Acceptance Criteria:**
- [ ] Data persisted to disk on critical writes
- [ ] Power loss simulation test passes
- [ ] Performance impact acceptable
- [ ] New test: `test_fsync_durability`

---

### Task 4.4: Add Temp Storage Quota
**Files:** `app/infrastructure/filesystem/manifest_storage.py`, `app/engine/downloader/orchestrator.py`
**Priority:** MEDIUM
**Issue:** No quota - runaway downloads fill disk.

**Changes:**
1. Add configurable max temp storage size
2. Check quota before creating new segment files
3. Enforce quota during download (pause if exceeded)
4. Clean up oldest completed/failed downloads' temp files

**Implementation:**
```python
# In JsonManifestStorage
def __init__(self, temp_base_dir: Path, max_temp_size_gb: float = 10.0):
    self._temp_base_dir = temp_base_dir
    self._max_temp_bytes = int(max_temp_size_gb * 1024**3)

def _check_quota(self, additional_bytes: int = 0) -> bool:
    total = sum(f.stat().st_size for f in self._temp_base_dir.rglob("*") if f.is_file())
    return (total + additional_bytes) <= self._max_temp_bytes

def _enforce_quota(self):
    # Delete oldest temp dirs for completed/failed downloads
    pass
```

**Acceptance Criteria:**
- [ ] Quota enforced for new downloads
- [ ] Old temp files cleaned up automatically
- [ ] Configurable limit
- [ ] New test: `test_temp_storage_quota`

---

## Phase 5: Testing & Documentation (Week 5-6)

### Task 5.1: Comprehensive Assembly Tests
**File:** `tests/integration/test_segmented_engine.py` (extend) or new `tests/unit/test_file_assembler.py`
**Priority:** CRITICAL

**Test Cases:**
1. `test_assemble_basic` - basic assembly works
2. `test_assemble_missing_segment` - raises FileNotFoundError
3. `test_assemble_incomplete_segment` - raises ValueError (NEW)
4. `test_assemble_corrupted_segment` - size mismatch detected
5. `test_assemble_unexpected_segment_size` - segment larger than range
6. `test_assemble_large_file` - >4GB assembly
7. `test_assemble_destination_conflicts` - existing file, read-only, symlink
8. `test_assemble_interrupted` - crash simulation, .assembling cleanup
8. `test_assemble_atomic_replacement` - verify os.replace behavior
9. `test_assemble_cleanup_behavior` - temp files removed on success, preserved on failure
10. `test_assemble_duplicate_indices` - two segments with same index
11. `test_assemble_discontinuous_ranges` - gap between segments
12. `test_assemble_checksum_verification` - checksum mismatch detected

---

### Task 5.2: Manifest Tests
**File:** `tests/unit/test_manifest_storage.py` (new)
**Priority:** HIGH

**Test Cases:**
1. `test_manifest_creation` - all fields serialized correctly
2. `test_manifest_updates` - concurrent saves, atomic replacement
3. `test_manifest_loading` - valid manifest loads, all fields mapped
4. `test_manifest_invalid_json` - malformed JSON returns None
5. `test_manifest_missing_fields` - partial manifest returns None
6. `test_manifest_schema_version` - version field handling
7. `test_manifest_interrupted_writes` - crash during save, .tmp cleanup
8. `test_manifest_concurrent_updates` - thread safety
9. `test_manifest_cleanup` - delete() removes manifest and temp dir
10. `test_manifest_path_traversal` - temp_file_path with ../ rejected
11. `test_manifest_negative_bytes` - negative downloaded_bytes rejected
12. `test_manifest_invalid_status` - invalid status string rejected

---

### Task 5.3: Recovery Tests
**File:** `tests/integration/test_recovery.py` (new)
**Priority:** CRITICAL

**Test Cases:**
1. `test_recovery_normal` - paused download resumes correctly
2. `test_recovery_missing_manifest` - recovery works without manifest
3. `test_recovery_missing_segments` - partial download detected, bytes clamped
4. `test_recovery_corrupted_manifest` - recovery doesn't crash
5. `test_recovery_db_manifest_inconsistency` - DB used as source of truth
6. `test_recovery_interrupted_assembly` - .assembling file detected and handled
7. `test_recovery_repeated` - idempotent, no duplicate state changes
8. `test_recovery_duplicate_prevention` - same download not recovered twice
9. `test_recovery_orphaned_segments` - filesystem scan finds and recovers
10. `test_recovery_invalid_state_transitions` - QUEUED/INSPECTING/RESUMING/VERIFYING/ASSEMBLING handled correctly
11. `test_recovery_assembling_state` - .assembling file checked, assembly completed or reset

---

### Task 5.4: Database Constraint Tests
**File:** `tests/integration/test_persistence.py` (extend)
**Priority:** HIGH

**Test Cases:**
1. `test_unique_segment_index_constraint` - duplicate insert fails
2. `test_download_status_check_constraint` - invalid status fails
3. `test_segment_status_check_constraint` - invalid status fails
4. `test_cascade_delete` - segments deleted with download
5. `test_foreign_key_enforcement` - orphaned segments prevented

---

### Task 5.5: Security Tests
**File:** `tests/unit/test_security.py` (new)
**Priority:** HIGH

**Test Cases:**
1. `test_path_traversal_manifest` - ../ in temp_file_path rejected
2. `test_path_traversal_db` - ../ in DB temp_file_path rejected
3. `test_symlink_following` - symlinks in temp dir handled safely
4. `test_filename_sanitization` - malicious filename handled
5. `test_manifest_validation` - all validation rules enforced
6. `test_sql_injection` - repository methods safe from injection

---

## Implementation Order Summary

| Phase | Task | File(s) | Priority |
|-------|------|---------|----------|
| 1 | 1.1 Segment completeness validation | `file_assembler.py` | CRITICAL |
| 1 | 1.2 Recovery state transitions | `recovery_manager.py`, `download.py` | CRITICAL |
| 1 | 1.3 Manifest validation | `manifest_storage.py` | CRITICAL |
| 1 | 1.4 Unique segment index constraint | `models.py` | CRITICAL |
| 1 | 1.5 Status CHECK constraint | `models.py` | CRITICAL |
| 2 | 2.1 Manifest integration in recovery | `recovery_manager.py` | HIGH |
| 2 | 2.2 Orphaned temp dir scan | `recovery_manager.py` | HIGH |
| 2 | 2.3 Incremental progress persistence | `orchestrator.py` | HIGH |
| 2 | 2.4 Manifest updates during download | `orchestrator.py`, `manifest_storage.py` | HIGH |
| 2 | 2.5 Manifest file locking | `manifest_storage.py` | HIGH |
| 3 | 3.1 Checksum verification | `file_assembler.py`, `download_validator.py` | HIGH |
| 3 | 3.2 Path traversal validation | `manifest_storage.py`, `repositories.py` | HIGH |
| 3 | 3.3 System temp for .assembling | `file_assembler.py` | MEDIUM |
| 3 | 3.4 JSON decode warning | `mappers.py` | MEDIUM |
| 4 | 4.1 Batch segment updates | `repositories.py` | MEDIUM |
| 4 | 4.2 Connection pooling | `database.py` | LOW |
| 4 | 4.3 fsync on critical writes | `file_assembler.py`, `manifest_storage.py` | MEDIUM |
| 4 | 4.4 Temp storage quota | `manifest_storage.py`, `orchestrator.py` | MEDIUM |
| 5 | 5.1 Assembly tests | `test_segmented_engine.py` / new | CRITICAL |
| 5 | 5.2 Manifest tests | `test_manifest_storage.py` (new) | HIGH |
| 5 | 5.3 Recovery tests | `test_recovery.py` (new) | CRITICAL |
| 5 | 5.4 DB constraint tests | `test_persistence.py` | HIGH |
| 5 | 5.5 Security tests | `test_security.py` (new) | HIGH |

---

## Risk Assessment

| Phase | Risk Level | Mitigation |
|-------|------------|------------|
| 1 | Low | Changes are additive validations; minimal behavior change |
| 2 | Medium | Recovery logic changes; requires careful testing with crash simulation |
| 3 | Medium | Security fixes; must not break legitimate use cases |
| 4 | Low-Medium | Performance optimizations; benchmark before/after |
| 5 | Low | Test infrastructure; no production code changes |

---

## Dependencies Between Tasks

```
1.1 → 3.1 (checksum verification builds on assembly validation)
1.2 → 2.1, 2.2 (recovery state fixes needed before recovery enhancements)
1.3 → 2.1, 2.2, 2.4 (manifest validation needed before using manifest in recovery)
1.4 → 2.3 (unique constraint prevents duplicates during incremental saves)
2.3 → 2.4 (incremental persistence enables manifest updates)
2.5 → 2.4 (file locking needed for concurrent manifest updates)
3.2 → 2.2 (path validation needed for orphaned dir scan)
```

---

## Estimated Effort

- **Phase 1:** 5-7 days (5 critical fixes)
- **Phase 2:** 7-10 days (5 recovery enhancements)
- **Phase 3:** 5-7 days (4 security/integrity fixes)
- **Phase 4:** 5-7 days (4 performance improvements)
- **Phase 5:** 7-10 days (comprehensive test suite)

**Total: ~4-6 weeks** for full implementation with comprehensive test coverage.

---

## Success Criteria

1. **Zero Critical Issues:** All CRITICAL findings (N6-01 through N6-04) resolved
2. **Zero High Issues:** All HIGH findings (N6-05 through N6-09) resolved
3. **Test Coverage:** >90% coverage for modified components
4. **Crash Consistency:** Simulated crash scenarios all recover correctly
5. **Security:** Path traversal and injection attempts all blocked
6. **Performance:** No regression in download throughput; measurable improvement in recovery time
7. **Backward Compatibility:** Existing downloads recover correctly after upgrade