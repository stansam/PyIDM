# PyIDM — Node 6: File Assembly, Storage & Persistence
## Deep Architectural Analysis, Implementation Audit, Integration Verification & Remediation Specification

---

## Executive Summary

This report presents the findings of an exhaustive engineering investigation of **Node 6: File Assembly, Storage & Persistence** within the PyIDM project. The investigation covered six primary components:

1. **File Assembly** — `app/engine/assembly/file_assembler.py`
2. **Manifest Storage** — `app/infrastructure/filesystem/manifest_storage.py`
3. **Recovery Manager** — `app/engine/recovery/recovery_manager.py`
4. **SQLite Persistence** — `app/infrastructure/persistence/database.py`, `repositories.py`, `mappers.py`, `models.py`
5. **Cross-Component Integration** — Orchestrator, Segment Workers, Worker Pool, Download Manager
6. **Domain Models & Services** — Download, Segment, SegmentCalculator, StateValidator

**Overall Assessment**: Node 6 is **architecturally sound with well-defined boundaries** but contains **critical correctness gaps** in crash consistency, atomicity guarantees, and recovery safety. The implementation demonstrates good separation of concerns, proper use of SQLAlchemy 2.0, and thoughtful domain modeling. However, several failure scenarios are not handled correctly, and the recovery mechanism has consistency vulnerabilities.

---

## Phase 1: Repository Discovery and Dependency Mapping

### 1.1 Component Relationships

```mermaid
graph TD
    subgraph "Application Layer"
        Main[main.py] --> Container[Container]
        Container --> DownloadManager[DownloadManager]
        Container --> QueueManager[QueueManager]
        Container --> RecoveryManager[RecoveryManager]
    end

    subgraph "Engine Layer"
        DownloadManager --> Orchestrator[DownloadOrchestrator]
        Orchestrator --> FileAssembler[FileAssembler]
        Orchestrator --> WorkerPool[WorkerPool]
        Orchestrator --> ManifestStorage[JsonManifestStorage]
        Orchestrator --> SegmentCalculator[SegmentCalculator]
        Orchestrator --> DownloadValidator[DownloadValidator]
        WorkerPool --> SegmentWorker[SegmentWorker]
        SegmentWorker --> HttpStreamClient[HttpStreamClient]
    end

    subgraph "Persistence Layer"
        Container --> Database[SQLite Engine]
        Database --> SessionFactory[Scoped Session]
        SessionFactory --> SqlDownloadRepository[SqlDownloadRepository]
        SessionFactory --> SqlSegmentRepository[SqlSegmentRepository]
        SqlDownloadRepository --> ModelMapper[ModelMapper]
        SqlSegmentRepository --> ModelMapper
        ModelMapper --> DownloadModel[DownloadModel]
        ModelMapper --> DownloadSegmentModel[DownloadSegmentModel]
    end

    subgraph "Filesystem Layer"
        ManifestStorage --> TempDir[.pyidm_temp/<download_id>/]
        TempDir --> ManifestFile[manifest.json]
        TempDir --> SegmentFiles[segment_XXX.part]
        FileAssembler --> AssemblingFile[.assembling]
        FileAssembler --> FinalFile[Destination File]
    end

    subgraph "Domain Layer"
        Orchestrator --> Download[Download Entity]
        Orchestrator --> Segment[DownloadSegment Entity]
        Download --> StateValidator[DownloadStateValidator]
        Segment --> ByteRange[ByteRange VO]
    end
```

### 1.2 Data Flow Boundaries

| Boundary | Producer | Consumer | Data Crossing |
|----------|----------|----------|---------------|
| Orchestrator → FileAssembler | `DownloadOrchestrator.run()` | `FileAssembler.assemble()` | `List[DownloadSegment]`, `Path`, `expected_total_size` |
| SegmentWorker → ManifestStorage | `SegmentWorker.run()` (via progress callback) | `JsonManifestStorage.save()` | `DownloadManifest` with `SegmentRecord[]` |
| Orchestrator → Repositories | `DownloadOrchestrator.run()` | `SqlDownloadRepository.save()`, `SqlSegmentRepository.save_all()` | `Download`, `List[DownloadSegment]` |
| RecoveryManager → Repositories | `RecoveryManager.scan_and_reconcile()` | `SqlDownloadRepository.get_active()`, `SqlSegmentRepository.get_by_download_id()` | `List[Download]`, `List[DownloadSegment]` |
| RecoveryManager → ManifestStorage | `RecoveryManager.scan_and_reconcile()` | `JsonManifestStorage.load()` | `DownloadManifest \| None` |
| Database → Domain | `ModelMapper.to_download_entity()` | `DownloadOrchestrator` | `Download` entity |
| Domain → Database | `ModelMapper.to_download_model()` | `SqlDownloadRepository.save()` | `DownloadModel` |

### 1.3 Resource Lifecycle Ownership

| Resource | Owner | Created By | Cleaned Up By |
|----------|-------|------------|---------------|
| SQLite Database | `Container` | `create_sqlite_engine()` | Application shutdown |
| DB Sessions | `scoped_session` | `session_factory()` | Request scope (per operation) |
| Temp Directory | `JsonManifestStorage` | `get_manifest_path().parent.mkdir()` | `manifest_storage.delete()` + orchestrator cleanup |
| Segment Files | `SegmentWorker` | `open(part_file, "wb")` | Orchestrator after assembly |
| Assembling File | `FileAssembler` | `open(assembling_path, "wb")` | `FileAssembler` (on success: atomic rename; on failure: unlink) |
| Manifest File | `JsonManifestStorage` | `save()` → `tmp_path.replace(path)` | `manifest_storage.delete()` |
| Worker Threads | `WorkerPool` | `ThreadPoolExecutor` | `WorkerPool.shutdown()` |
| Orchestrator Threads | `DownloadManager` | `threading.Thread` | `DownloadManager._run_orchestrator()` finally block |

---

## Phase 2: File Assembler Deep Audit

### 2.1 Assembly Correctness

**Current Implementation** (`app/engine/assembly/file_assembler.py:18-61`):

```python
def assemble(
    self,
    segments: list[DownloadSegment],
    final_destination: Path,
    expected_total_size: int,
) -> Path:
    final_destination.parent.mkdir(parents=True, exist_ok=True)
    assembling_path = final_destination.with_suffix(
        final_destination.suffix + ASSEMBLING_SUFFIX
    )

    sorted_segments = sorted(segments, key=lambda s: s.segment_index)

    try:
        with open(assembling_path, "wb") as outfile:
            for seg in sorted_segments:
                if not seg.temp_file_path or not seg.temp_file_path.exists():
                    raise FileNotFoundError(
                        f"Missing part file for segment {seg.segment_index}: {seg.temp_file_path}"
                    )

                with open(seg.temp_file_path, "rb") as infile:
                    while True:
                        chunk = infile.read(self._chunk_size)
                        if not chunk:
                            break
                        outfile.write(chunk)

        # Verification
        actual_size = assembling_path.stat().st_size
        if expected_total_size > 0 and actual_size != expected_total_size:
            raise ValueError(
                f"Assembled file size ({actual_size}) does not match expected ({expected_total_size})"
            )

        # Atomic rename
        os.replace(assembling_path, final_destination)
        return final_destination

    except Exception:
        if assembling_path.exists():
            assembling_path.unlink()
        raise
```

**Findings**:

| Aspect | Status | Details |
|--------|--------|---------|
| Segment Ordering | ✅ Correct | Sorted by `segment_index` |
| Segment-to-Byte-Range Mapping | ⚠️ Implicit | Relies on segment order matching byte ranges; no explicit validation |
| Concatenation Strategy | ✅ Correct | Sequential streaming copy |
| Expected Size Verification | ✅ Present | Post-assembly size check |
| Missing Segments | ✅ Detected | `FileNotFoundError` raised |
| Incomplete Segments | ❌ Not Detected | No validation that `seg.downloaded_bytes == seg.byte_range.length` |
| Empty Segments | ⚠️ Handled | Zero-byte segments copied (may be valid for sparse files) |
| Duplicate Segments | ❌ Not Detected | Duplicate `segment_index` would cause data duplication |
| Overlapping/Discontinuous Ranges | ❌ Not Validated | No check for gaps or overlaps |
| Single-Connection Downloads | ✅ Works | Single segment with index 0 |
| Multi-Connection Downloads | ✅ Works | Multiple segments sorted by index |

**Critical Gap**: The assembler **does not validate** that each segment is complete (`seg.is_complete`) before assembly. An incomplete segment would be partially copied, producing a corrupted output file that passes the size check if other segments overcompensate.

### 2.2 Temporary and Destination Files

| Aspect | Implementation | Risk |
|--------|----------------|------|
| Temp File Creation | `final_destination.with_suffix(suffix + ".assembling")` | Same directory as destination |
| `.assembling` Lifecycle | Created → Written → Verified → `os.replace()` → Deleted on error | ✅ Good |
| Destination Handling | `os.replace()` atomic replacement | ✅ Atomic on POSIX; Windows: atomic if same volume |
| Existing Destination | Overwritten by `os.replace()` | ⚠️ No backup; previous file lost |
| Naming Collisions | Uses destination filename + suffix | Low risk (unique per download) |
| Temp Directory Cleanup | Not handled by assembler | Orchestrator cleans segment files post-assembly |
| Incomplete Assembly Cleanup | `except: assembling_path.unlink()` | ✅ Handled |
| File Locking | None | ❌ Concurrent assembly possible |
| Concurrent Assembly | Not prevented | ❌ Race condition if same download assembled twice |

### 2.3 Atomicity and Integrity

| Property | Implementation | Assessment |
|----------|----------------|------------|
| Temporary File Placement | Same directory as destination | ✅ Same filesystem (atomic rename works) |
| `os.replace()` Behavior | Atomic on POSIX; Windows: atomic if same volume | ✅ Generally safe |
| Filesystem Boundaries | Not checked | ⚠️ If temp dir on different volume, `os.replace` fails |
| Flush/Sync | Implicit via `with` block close | ⚠️ No explicit `fsync()` |
| File Descriptor Management | Context managers (`with`) | ✅ Proper |
| Partial Writes | Streamed in 64KB chunks | ✅ Memory safe |
| Assembly Interruption | Exception → cleanup → re-raise | ✅ No partial destination |
| Destination Replacement | `os.replace(assembling, final)` | ✅ Atomic |
| Post-Assembly Verification | Size check only | ❌ No checksum/hash verification |

**Critical Finding**: No integrity verification beyond file size. A corrupted download (e.g., HTML error page served instead of binary) would pass assembly if size matches.

### 2.4 Error Handling

| Error Scenario | Handling | Propagation |
|----------------|----------|-------------|
| Missing Segment File | `FileNotFoundError` raised | ✅ Propagated |
| Permission Errors | Exception caught → cleanup → re-raise | ✅ Propagated |
| Disk Full | `OSError` (errno 28) → cleanup → re-raise | ✅ Propagated |
| File Locking Errors | Not specifically handled | ⚠️ Generic exception |
| Destination Directory Unavailable | `mkdir(parents=True, exist_ok=True)` | ✅ Created if missing |
| Unexpected I/O Exceptions | Caught → cleanup → re-raise | ✅ Propagated |
| Interrupted Writes | Exception during write → cleanup | ✅ No partial file |
| Cleanup Failures | `unlink()` in except block may fail | ⚠️ Not handled |

### 2.5 Performance

| Metric | Implementation | Assessment |
|--------|----------------|------------|
| Memory Consumption | 64KB chunk buffer | ✅ Constant, low |
| Buffer Size | `DEFAULT_CHUNK_SIZE_BYTES = 65536` | ✅ Reasonable |
| File Copying Strategy | Sequential read/write per segment | ✅ Efficient |
| Large File Handling | Streaming, no full-file load | ✅ Scales |
| Sequential vs Concurrent | Sequential segment processing | ✅ Avoids disk thrashing |
| Unnecessary I/O | None detected | ✅ |
| File Descriptor Usage | 2 open at a time (in + out) | ✅ Minimal |

---

## Phase 3: Manifest Storage Deep Audit

### 3.1 Manifest Structure

**Current Schema** (`app/infrastructure/filesystem/manifest_storage.py:13-38`):

```python
@dataclass
class SegmentRecord:
    id: str
    segment_index: int
    start_byte: int
    end_byte: int
    downloaded_bytes: int
    status: str
    temp_file_path: str | None

@dataclass
class DownloadManifest:
    download_id: str
    total_size: int
    strategy: str
    etag: str | None
    last_modified: str | None
    created_at: str
    # S32A: Rich metadata for HLS/DASH/live streams
    media_type: str | None = None
    variant: dict[str, object] | None = None
    companion_audio_url: str | None = None
    is_live: bool = False
    codecs: str | None = None
    segments: list[SegmentRecord] = field(default_factory=list)
```

**Completeness Analysis**:

| Required Field | Present | Notes |
|----------------|---------|-------|
| Download Identifier | ✅ | `download_id` |
| Source URL | ❌ | Not stored (in DB only) |
| Destination Path | ❌ | Not stored (in DB only) |
| Filename | ❌ | Not stored (in DB only) |
| Expected File Size | ✅ | `total_size` |
| Downloaded Byte Ranges | ✅ | Per-segment `start_byte`, `end_byte`, `downloaded_bytes` |
| Segment Identifiers | ✅ | `id` |
| Segment File Locations | ✅ | `temp_file_path` |
| Segment Completion Status | ✅ | `status` + `downloaded_bytes` |
| Download Configuration | ✅ | `strategy`, `connection_count` (via segment count) |
| Connection Count | ⚠️ Implicit | Derived from segment count |
| Download State | ❌ | Not stored (in DB only) |
| Validation Information | ❌ | No checksums |
| Creation/Update Timestamps | ✅ | `created_at` (ISO format) |
| HTTP Metadata | ✅ | `etag`, `last_modified`, `content_type` (via DB) |
| Rich Media Metadata | ✅ | `media_type`, `variant`, `companion_audio_url`, `is_live`, `codecs` |

**Gap**: Manifest lacks source URL, destination path, and filename — making it insufficient for standalone recovery without database.

### 3.2 Serialization and Deserialization

**Save** (`manifest_storage.py:50-58`):
```python
def save(self, manifest: DownloadManifest) -> None:
    path = self.get_manifest_path(DownloadId(Path(manifest.download_id).name))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".tmp")

    data = asdict(manifest)
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    tmp_path.replace(path)
```

**Load** (`manifest_storage.py:60-84`):
```python
def load(self, download_id: DownloadId) -> DownloadManifest | None:
    path = self.get_manifest_path(download_id)
    if not path.exists():
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        segments = [SegmentRecord(**s) for s in data["segments"]]
        return DownloadManifest(
            download_id=data["download_id"],
            total_size=data["total_size"],
            strategy=data["strategy"],
            etag=data.get("etag"),
            last_modified=data.get("last_modified"),
            created_at=data["created_at"],
            media_type=data.get("media_type"),
            variant=data.get("variant"),
            companion_audio_url=data.get("companion_audio_url"),
            is_live=data.get("is_live", False),
            codecs=data.get("codecs"),
            segments=segments,
        )
    except Exception:
        return None
```

**Findings**:

| Aspect | Status | Issue |
|--------|--------|-------|
| JSON Serialization | ✅ | `asdict()` handles dataclasses |
| JSON Deserialization | ⚠️ | **No validation** — `SegmentRecord(**s)` accepts any fields |
| Type Validation | ❌ | Missing — strings accepted for int fields |
| Missing Fields | ❌ | `KeyError` caught by broad `except Exception` → returns `None` |
| Invalid Fields | ❌ | Extra fields silently ignored |
| Unexpected Values | ❌ | Negative `downloaded_bytes` accepted |
| Schema Versioning | ❌ | No version field; no migration path |
| Corrupted Manifest | ⚠️ | Returns `None` (silent failure) |
| Empty Manifest | ⚠️ | Returns `None` |
| Backward Compatibility | ❌ | No handling for old schema |

**Critical Gap**: Deserialization performs **zero validation**. Malformed or malicious manifest data could cause:
- Negative `downloaded_bytes` → incorrect progress
- Invalid `temp_file_path` → path traversal (see Security)
- Missing required fields → `KeyError` swallowed → `None` returned → recovery skips download

### 3.3 Atomic Persistence

| Property | Implementation | Assessment |
|----------|----------------|------------|
| Temporary File | `.tmp` suffix | ✅ |
| Atomic Replacement | `tmp_path.replace(path)` | ✅ `Path.replace()` uses `os.replace()` |
| Concurrent Writes | Not protected | ❌ Race condition |
| Partial Writes | Written to `.tmp` first | ✅ Protected |
| File Synchronization | No explicit `fsync()` | ⚠️ Data in OS cache |
| Write Ordering | Single file | ✅ N/A |
| Manifest Corruption | Broad `except` returns `None` | ⚠️ Silent data loss |
| Backup/Recovery | None | ❌ No backup |

**Critical Gap**: **No file locking** — concurrent `save()` calls (e.g., from multiple threads) can corrupt manifest. The orchestrator saves manifest after segment creation and after each segment update, but no synchronization exists.

### 3.4 Manifest Lifecycle

| Stage | Implementation | Assessment |
|-------|----------------|------------|
| Creation | `orchestrator.run()` lines 200-228 | ✅ Created with initial segments |
| Updates During Download | Not implemented in orchestrator | ❌ **Manifest not updated during download** |
| Segment Progress Persistence | Only in DB (`segment_repo.update_segment`) | ❌ Manifest out of sync |
| Loading | `RecoveryManager.scan_and_reconcile()` | ✅ Loaded at startup |
| Validation | None (broad `except`) | ❌ |
| Cleanup After Success | `orchestrator.run()` line 342: `manifest_storage.delete()` | ✅ |
| Preservation After Failure | Not deleted on failure | ✅ Preserved for recovery |
| Schema Migration | None | ❌ |

**Critical Finding**: **Manifest is not updated during download progress**. Only the database is updated (`segment_repo.update_segment`). This means:
- Manifest becomes stale immediately after creation
- Recovery relies on database + filesystem inspection, not manifest
- Manifest serves only as initial segment plan, not progress tracker

### 3.5 Security and Filesystem Safety

| Risk | Current State | Mitigation Needed |
|------|---------------|-------------------|
| Path Traversal | `temp_file_path` stored as string, loaded as `Path()` | ❌ No validation — could escape temp dir |
| Invalid Filenames | Not validated | ❌ |
| Unsafe Manifest Paths | `get_manifest_path()` uses `DownloadId` name | ✅ UUID-based, safe |
| Unexpected File References | `temp_file_path` from manifest used directly | ❌ No validation |
| Symlink Considerations | Not handled | ⚠️ `Path.exists()` follows symlinks |
| Malformed JSON | Caught by broad `except` | ⚠️ Silent failure |
| Untrusted Metadata | `variant: dict[str, object]` — arbitrary data | ❌ No validation |
| Unsafe Deserialized Values | `SegmentRecord(**s)` — no validation | ❌ Critical |

---

## Phase 4: Recovery Manager Deep Audit

### 4.1 Startup Recovery Lifecycle

**Current Implementation** (`app/engine/recovery/recovery_manager.py:39-92`):

```python
def scan_and_reconcile(self) -> list[RecoveryCandidate]:
    active_downloads = self._download_repo.get_active()
    candidates: list[RecoveryCandidate] = []

    for dl in active_downloads:
        self._manifest_storage.load(dl.id)  # Result ignored!
        segments = self._segment_repo.get_by_download_id(dl.id)

        if not segments:
            # No segments recorded, reset to PENDING
            dl.downloaded_bytes = 0
            dl.status = DownloadStatus.PENDING
            self._download_repo.save(dl)
            candidates.append(RecoveryCandidate(...))
            continue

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
        dl.status = DownloadStatus.PAUSED
        self._download_repo.save(dl)

        candidates.append(RecoveryCandidate(...))
```

**Findings**:

| Step | Implementation | Issue |
|------|----------------|-------|
| Discover Incomplete Downloads | `download_repo.get_active()` | ✅ Gets DOWNLOADING, QUEUED, INSPECTING, PAUSING, PAUSED, RESUMING, VERIFYING, ASSEMBLING |
| Locate Manifests | `manifest_storage.load(dl.id)` | ❌ **Result ignored** — manifest not used for reconciliation |
| Load Database Records | `segment_repo.get_by_download_id()` | ✅ |
| Inspect Temp Directories | Via `seg.temp_file_path.exists()` | ✅ |
| Identify Incomplete Segments | `seg.downloaded_bytes < seg.byte_range.length` | ✅ |
| Reconstruct Download State | Sets `dl.downloaded_bytes`, `dl.status = PAUSED` | ✅ |
| Handle Invalid Records | Broad try/except not present | ⚠️ Exceptions propagate |
| Register with Download Manager | Returns `RecoveryCandidate` list | ⚠️ Caller must act on candidates |

**Critical Gap**: **Manifest is loaded but completely ignored**. Recovery uses only database segments + filesystem inspection. The manifest's segment records (which may have different `downloaded_bytes`) are discarded.

### 4.2 Recovery Consistency

**Consistency Sources**:
1. **SQLite Database** — `DownloadModel`, `DownloadSegmentModel`
2. **Domain Objects** — `Download`, `DownloadSegment` (mapped from DB)
3. **Manifest** — `DownloadManifest` (loaded but ignored)
4. **Temporary Segment Files** — `.part` files on disk
5. **Final Destination Files** — Completed files in destination directory

**Inconsistency Scenarios**:

| Scenario | Current Behavior | Correct Behavior |
|----------|------------------|------------------|
| DB says DOWNLOADING, no manifest | Resets to PENDING (segments empty) | ✅ Reasonable |
| Manifest references missing segment files | Segments marked 0 bytes, `all_parts_valid=False` | ✅ Handled |
| Segment files exist, DB record missing | Not discovered (only active DB downloads scanned) | ❌ **Orphaned segments not recovered** |
| DB says COMPLETED, destination incomplete | Not in `get_active()` — not recovered | ❌ **False completion not detected** |
| Assembly interrupted (`.assembling` exists) | Not checked | ❌ **Partial assembly not detected** |
| Destination exists but not verified | Not checked | ❌ **Corrupted final file not detected** |
| Manifest and DB have different progress | Manifest ignored, DB + disk used | ⚠️ Works but wastes manifest |

**Critical Finding**: **Orphaned segment files** (disk has segments, DB has no record) are **never recovered**. This can happen if:
- DB write fails after segment file creation
- Download record deleted but temp files not cleaned up

### 4.3 Interrupted Operation Recovery

| Interruption Point | Recoverable? | Mechanism |
|--------------------|--------------|-----------|
| Download Initialization | ✅ | Reset to PENDING |
| Segment Downloading | ✅ | Disk bytes clamped, resume from offset |
| Segment Completion | ✅ | Segment marked COMPLETED in DB |
| Manifest Updates | N/A | Manifest not updated during download |
| Database Updates | ✅ | Transactional (SQLAlchemy) |
| File Assembly | ❌ | `.assembling` file not checked; destination may be partial |
| Final File Replacement | ❌ | If `os.replace` succeeds, DB says COMPLETED; if fails, exception |
| Cleanup | ❌ | Temp files deleted only on success |

**Critical Gap**: **Assembly interruption not recoverable**. If crash occurs during `FileAssembler.assemble()`:
- `.assembling` file may exist (partial)
- Destination file may be replaced (if `os.replace` completed)
- DB may say COMPLETED or ASSEMBLING
- Recovery does not check for `.assembling` files

### 4.4 Recovery Safety

| Safety Property | Current Implementation | Assessment |
|-----------------|------------------------|------------|
| No Overwrite Valid Files | Recovery only pauses downloads | ✅ Safe |
| No Reuse Corrupted Segments | Disk size clamped to actual | ✅ Safe |
| No Duplicate Downloads | Only processes `get_active()` | ✅ Safe |
| No Multiple Workers | Recovery doesn't start workers | ✅ Safe |
| No Delete Resumption Data | Only updates DB, doesn't delete | ✅ Safe |
| Inaccessible Files Handled | `exists()` check before `stat()` | ✅ Safe |
| Idempotent | Multiple runs: clamps to disk each time | ⚠️ **Not fully idempotent** — DB updated each run |

**Idempotency Issue**: Each `scan_and_reconcile()` call updates segment `downloaded_bytes` in DB to match disk. If disk hasn't changed, this is a no-op write. But if recovery runs twice with a download in progress (unlikely at startup), it could interfere.

### 4.5 Recovery State Transitions

**Current Transition**: All recovered downloads → `DownloadStatus.PAUSED`

**State Machine** (`app/domain/downloads/services/state_validator.py`):

```python
_VALID_TRANSITIONS = {
    DownloadStatus.PENDING: {INSPECTING, QUEUED, CANCELLED},
    DownloadStatus.QUEUED: {INSPECTING, DOWNLOADING, CANCELLED},
    DownloadStatus.INSPECTING: {QUEUED, DOWNLOADING, FAILED, CANCELLED},
    DownloadStatus.DOWNLOADING: {PAUSING, VERIFYING, FAILED, CANCELLED},
    DownloadStatus.PAUSING: {PAUSED, FAILED},
    DownloadStatus.PAUSED: {RESUMING, CANCELLED},
    DownloadStatus.RESUMING: {DOWNLOADING, FAILED, CANCELLED},
    DownloadStatus.VERIFYING: {ASSEMBLING, FAILED},
    DownloadStatus.ASSEMBLING: {COMPLETED, FAILED},
    DownloadStatus.COMPLETED: {},
    DownloadStatus.FAILED: {PENDING},
    DownloadStatus.CANCELLED: {},
}
```

**Recovery Transition Validity**:

| Original State | Recovery Sets | Valid? |
|----------------|---------------|--------|
| DOWNLOADING | PAUSED | ✅ (DOWNLOADING → PAUSING → PAUSED) |
| QUEUED | PAUSED | ❌ **Invalid** — QUEUED → PAUSED not allowed |
| INSPECTING | PAUSED | ❌ **Invalid** — INSPECTING → PAUSED not allowed |
| PAUSING | PAUSED | ✅ |
| PAUSED | PAUSED | ✅ (no-op) |
| RESUMING | PAUSED | ❌ **Invalid** — RESUMING → PAUSED not allowed |
| VERIFYING | PAUSED | ❌ **Invalid** — VERIFYING → PAUSED not allowed |
| ASSEMBLING | PAUSED | ❌ **Invalid** — ASSEMBLING → PAUSED not allowed |

**Critical Finding**: **Recovery forces invalid state transitions** for QUEUED, INSPECTING, RESUMING, VERIFYING, ASSEMBLING downloads. The `Download.transition_to()` uses `DownloadStateValidator.validate()` which will raise `InvalidTransitionError`.

**Wait** — looking at the recovery code again, it directly sets `dl.status = DownloadStatus.PAUSED` **bypassing** `transition_to()`. This violates the domain model's encapsulation and state machine invariants.

---

## Phase 5: SQLite Persistence Deep Audit

### 5.1 Database Initialization and Lifecycle

**Configuration** (`app/infrastructure/persistence/database.py:15-40`):

```python
def configure_sqlite_pragmas(db_engine: Engine) -> None:
    @event.listens_for(db_engine, "connect")
    def set_pragmas(dbapi_connection: SqliteConnection, connection_record: object) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode = WAL;")
        cursor.execute("PRAGMA synchronous = NORMAL;")
        cursor.execute("PRAGMA busy_timeout = 5000;")
        cursor.execute("PRAGMA foreign_keys = ON;")
        cursor.execute("PRAGMA cache_size = -65536;")  # 64 MB RAM cache
        cursor.execute("PRAGMA mmap_size = 268435456;")  # 256 MB memory-mapped I/O
        cursor.execute("PRAGMA temp_store = MEMORY;")
        cursor.close()

def create_sqlite_engine(db_path: Path) -> Engine:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        poolclass=NullPool,
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    configure_sqlite_pragmas(engine)
    return engine
```

**Assessment**:

| Setting | Value | Assessment |
|---------|-------|------------|
| Journal Mode | WAL | ✅ Excellent for concurrency |
| Synchronous | NORMAL | ✅ Good balance (fsync at checkpoint) |
| Busy Timeout | 5000ms | ✅ Reasonable |
| Foreign Keys | ON | ✅ Enforced |
| Cache Size | 64MB | ✅ Good for performance |
| Mmap Size | 256MB | ✅ Good for large DBs |
| Temp Store | MEMORY | ✅ Fast temp tables |
| Connection Pool | NullPool | ✅ Thread-safe (new connection per request) |
| check_same_thread | False | ✅ Required for multi-threaded access |

**Issue**: `NullPool` creates a new connection for every session. With `scoped_session`, this means each thread gets its own connection, but connections are not reused. This is acceptable for SQLite with WAL but could be optimized with `QueuePool` (though SQLite doesn't support true connection pooling well).

### 5.2 Database Models

**Models** (`app/infrastructure/persistence/models.py`):

```python
class DownloadModel(Base):
    __tablename__ = "downloads"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    destination_directory: Mapped[str] = mapped_column(Text, nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PENDING")
    strategy: Mapped[str | None] = mapped_column(String(32), nullable=True)
    total_size: Mapped[int] = mapped_column(BigInteger, default=-1)
    downloaded_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    connection_count: Mapped[int] = mapped_column(Integer, default=4)
    priority: Mapped[int] = mapped_column(Integer, default=2)
    category: Mapped[str] = mapped_column(String(64), default="OTHER")
    queue_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    etag: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_modified: Mapped[str | None] = mapped_column(String(255), nullable=True)
    content_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    custom_headers: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON-encoded
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    speed_limit_bps: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    started_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    completed_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    segments: Mapped[list[DownloadSegmentModel]] = relationship(
        "DownloadSegmentModel", back_populates="download", cascade="all, delete-orphan"
    )

class DownloadSegmentModel(Base):
    __tablename__ = "download_segments"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    download_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("downloads.id", ondelete="CASCADE"), nullable=False
    )
    segment_index: Mapped[int] = mapped_column(Integer, nullable=False)
    start_byte: Mapped[int] = mapped_column(BigInteger, nullable=False)
    end_byte: Mapped[int] = mapped_column(BigInteger, nullable=False)
    downloaded_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    status: Mapped[str] = mapped_column(String(32), default="PENDING")
    temp_file_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    completed_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    download: Mapped[DownloadModel] = relationship("DownloadModel", back_populates="segments")
```

**Findings**:

| Aspect | Status | Issue |
|--------|--------|-------|
| Primary Keys | ✅ | UUID strings (36 chars) |
| Foreign Keys | ✅ | `download_id` with CASCADE delete |
| Unique Constraints | ❌ | No unique constraint on `(download_id, segment_index)` |
| Indexes | ✅ | Status, created_at, category, active downloads |
| Check Constraints | ✅ | `start_byte <= end_byte` |
| Nullable Fields | ✅ | Appropriate |
| Default Values | ✅ | Sensible defaults |
| Timestamp Handling | ✅ | Milliseconds since epoch (int) |
| State Representation | ✅ | String enum values |
| Cascade Delete | ✅ | Segments deleted with download |

**Critical Gap**: **No unique constraint on `(download_id, segment_index)`**. This allows duplicate segment indices for the same download, which would break assembly ordering and cause data corruption.

### 5.3 Repositories

**Implementation** (`app/infrastructure/persistence/repositories.py`):

```python
class SqlDownloadRepository(DownloadRepository):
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

    def get_active(self) -> list[Download]:
        with self._session_factory() as session:
            stmt = (
                select(DownloadModel)
                .where(
                    DownloadModel.status.in_(
                        [
                            DownloadStatus.DOWNLOADING.value,
                            DownloadStatus.QUEUED.value,
                            DownloadStatus.INSPECTING.value,
                            DownloadStatus.PAUSING.value,
                            DownloadStatus.PAUSED.value,
                            DownloadStatus.RESUMING.value,
                            DownloadStatus.VERIFYING.value,
                            DownloadStatus.ASSEMBLING.value,
                        ]
                    )
                )
                .order_by(desc(DownloadModel.created_at))
            )
            models = session.scalars(stmt).all()
            return [ModelMapper.to_download_entity(m) for m in models]

    def update_status(self, download_id: DownloadId, status: DownloadStatus) -> None:
        with self._session_factory() as session:
            stmt = (
                update(DownloadModel)
                .where(DownloadModel.id == str(download_id))
                .values(status=status.value)
            )
            session.execute(stmt)
            session.commit()

class SqlSegmentRepository(SegmentRepository):
    def save_all(self, segments: list[DownloadSegment]) -> None:
        with self._session_factory() as session:
            for seg in segments:
                model = ModelMapper.to_segment_model(seg)
                session.merge(model)
            session.commit()

    def update_segment(self, segment: DownloadSegment) -> None:
        with self._session_factory() as session:
            stmt = (
                update(DownloadSegmentModel)
                .where(DownloadSegmentModel.id == str(segment.id))
                .values(
                    downloaded_bytes=segment.downloaded_bytes,
                    status=segment.status.value,
                    retry_count=segment.retry_count,
                    completed_at=int(segment.completed_at.timestamp() * 1000)
                    if segment.completed_at
                    else None,
                )
            )
            session.execute(stmt)
            session.commit()
```

**Findings**:

| Aspect | Status | Issue |
|--------|--------|-------|
| CRUD Operations | ✅ | Complete |
| Query Correctness | ✅ | Proper filtering |
| Transaction Boundaries | ✅ | Per-method commit |
| Error Propagation | ✅ | Exceptions propagate |
| Duplicate Handling | ⚠️ | `merge()` handles upserts |
| Concurrent Operations | ✅ | Separate sessions per call |
| Resource Management | ✅ | Context managers |
| Repository Responsibilities | ✅ | Clean separation |

**Critical Gap**: **`update_segment` does not update `temp_file_path`**. If a segment's temp file path changes (unlikely but possible), it won't be persisted. Also, `started_at` is not updated when segment transitions to DOWNLOADING.

### 5.4 Mappers

**Implementation** (`app/infrastructure/persistence/mappers.py`):

```python
class ModelMapper:
    @staticmethod
    def to_download_model(entity: Download) -> DownloadModel:
        return DownloadModel(
            id=str(entity.id),
            url=entity.url.raw,
            destination_directory=str(entity.destination_directory),
            filename=entity.filename,
            status=entity.status.value,
            strategy=entity.strategy.value if entity.strategy else None,
            total_size=entity.total_size,
            downloaded_bytes=entity.downloaded_bytes,
            connection_count=entity.connection_count,
            priority=int(entity.priority),
            category=entity.category.value,
            queue_id=str(entity.queue_id) if entity.queue_id else None,
            etag=entity.etag,
            last_modified=entity.last_modified,
            content_type=entity.content_type,
            custom_headers=json.dumps(entity.custom_headers.to_dict()),
            error_message=entity.error_message,
            error_category=entity.error_category.value if entity.error_category else None,
            speed_limit_bps=entity.speed_limit_bps,
            created_at=int(entity.created_at.timestamp() * 1000),
            started_at=int(entity.started_at.timestamp() * 1000) if entity.started_at else None,
            completed_at=int(entity.completed_at.timestamp() * 1000)
            if entity.completed_at
            else None,
        )

    @staticmethod
    def to_download_entity(model: DownloadModel) -> Download:
        headers_dict: dict[str, str] = {}
        if model.custom_headers:
            try:
                headers_dict = json.loads(model.custom_headers)
            except Exception:
                headers_dict = {}
        # ... constructs Download entity
```

**Findings**:

| Aspect | Status | Issue |
|--------|--------|-------|
| DB → Domain Conversion | ✅ | Complete |
| Domain → DB Conversion | ✅ | Complete |
| Field Completeness | ✅ | All fields mapped |
| Optional Field Handling | ✅ | Proper None checks |
| Enum Conversion | ✅ | `.value` / `Enum(value)` |
| Datetime Conversion | ✅ | Milliseconds ↔ datetime |
| Default Values | ✅ | Handled |
| Invalid Record Handling | ⚠️ | JSON decode error → empty dict (silent) |
| Backward Compatibility | ❌ | No version field |

**Issue**: `custom_headers` JSON decode failure silently returns empty dict — **data loss without warning**.

### 5.5 Data Integrity

| Integrity Risk | Current Protection | Gap |
|----------------|-------------------|-----|
| Duplicate Download Records | PK on `id` | ✅ |
| Orphaned Segments | FK with CASCADE | ✅ |
| Missing Records | Not applicable | N/A |
| Invalid Status Values | String column, no CHECK | ❌ No constraint |
| Inconsistent File Paths | Not validated | ❌ |
| Corrupted DB Records | SQLAlchemy validation | ⚠️ Partial |
| Stale Progress | Updated per-chunk | ✅ |
| Inconsistent Timestamps | Not validated | ❌ |
| Missing Metadata | Not validated | ❌ |

**Critical Gap**: **No CHECK constraint on `status` column** — invalid status strings can be inserted.

### 5.6 Concurrency and Transactions

**Thread Safety Model**:
- `NullPool` → new connection per session
- `scoped_session` → thread-local session
- Each repository method creates its own session scope
- SQLite WAL mode allows concurrent readers + one writer

**Assessment**:

| Scenario | Handling | Risk |
|----------|----------|------|
| Multiple Download Workers | Separate sessions | ✅ Safe |
| Concurrent DB Writes | SQLite WAL + busy_timeout | ✅ Safe (serialized) |
| Transaction Boundaries | Per-method commit | ✅ Atomic per operation |
| Lock Contention | 5s busy_timeout | ⚠️ May timeout under heavy load |
| Race Conditions | No application-level locks | ⚠️ Possible lost updates |
| Partial Transactions | SQLAlchemy session rollback on exception | ✅ Safe |
| Shutdown During Writes | No explicit handling | ⚠️ In-flight transactions may not commit |

**Critical Gap**: **Lost update risk** — `update_segment` reads segment from DB, modifies in memory, then writes back. If two threads update the same segment concurrently, one update is lost. However, each segment is owned by one worker, so this is unlikely in practice.

---

## Phase 6: Cross-Component Integration Audit

### 6.1 Download Lifecycle Integration

**Complete Lifecycle Trace**:

```
INSPECT
  → Orchestrator.run() line 128-155
  → http_client.inspect()
  → Sets total_size, etag, strategy
  → download_repo.save()

SEGMENT
  → Orchestrator.run() line 157-243
  → segment_repo.get_by_download_id() (resume) OR SegmentCalculator.calculate() (new)
  → Creates segment files in temp_dir
  → segment_repo.save_all()
  → manifest_storage.save() (initial manifest only)

DOWNLOAD
  → Orchestrator.run() line 253-273
  → Creates SegmentWorker per incomplete segment
  → worker_pool.execute_workers()
  → SegmentWorker.run() streams chunks to segment temp file
  → Progress callback → ProgressAggregator → ProgressReporter
  → segment_repo.save_all() after workers complete
  → download_repo.save() with updated downloaded_bytes

PERSIST PROGRESS
  → SegmentWorker.record_progress() updates segment.downloaded_bytes
  → ProgressAggregator.record_chunk() updates download.downloaded_bytes
  → Orchestrator saves both to DB after workers
  → **Manifest NOT updated during download**

ASSEMBLE
  → Orchestrator.run() line 306-318
  → download.status = ASSEMBLING
  → file_assembler.assemble(segments, final_path, total_size)
  → Streams each segment file to .assembling temp file
  → Size verification
  → os.replace(.assembling, final_path)

VERIFY
  → Orchestrator.run() line 320-324
  → DownloadValidator.validate(download, final_path)
  → Checks file exists, non-empty, size matches, not HTML/manifest

COMPLETE
  → Orchestrator.run() line 326-342
  → download.status = COMPLETED
  → download_repo.save()
  → Cleanup: delete segment files, delete manifest
```

**Integration Gaps**:

| Stage | Expected | Actual | Gap |
|-------|----------|--------|-----|
| Orchestrator → Assembler | Segments complete & verified | Segments checked for `is_complete` | ✅ |
| Workers → Manifest | Progress persisted to manifest | **Manifest not updated** | ❌ Critical |
| DB → Assembly | Segments reflect actual disk | Recovery clamps at startup only | ⚠️ Runtime drift possible |
| Assembly → Verify | File assembled atomically | ✅ | ✅ |
| Verify → Complete | Validation passes | ✅ | ✅ |
| Complete → Cleanup | Temp files removed | ✅ | ✅ |

### 6.2 Failure Propagation

| Failure Point | Detection | Propagation | Recovery |
|---------------|-----------|-------------|----------|
| Disk Full (SegmentWorker) | `OSError` errno 28 | `ErrorClassifier` → `DISK_FULL` → not retryable → exception | Orchestrator catches → marks FAILED |
| Manifest Write Failure | `OSError` in `save()` | Exception propagates | Orchestrator catches → marks FAILED |
| Database Write Failure | SQLAlchemy exception | Exception propagates | Orchestrator catches → marks FAILED |
| Missing Segment (Assembly) | `FileNotFoundError` in assembler | Exception propagates | Orchestrator catches → marks FAILED |
| Assembly Failure | Any exception in assembler | Exception propagates | Orchestrator catches → marks FAILED |
| Verification Failure | `ValidationResult.ok=False` | `RuntimeError` raised | Orchestrator catches → marks FAILED |
| Recovery Failure | Exception in `scan_and_reconcile` | Exception propagates to `main()` | App startup fails |

**Assessment**: Failures generally propagate correctly to orchestrator's exception handler, which marks download FAILED. **However**: manifest write failures during download are not detected because manifest is not written during download.

### 6.3 Consistency Between Storage Layers

**Four Storage Layers**:

| Layer | Content | Updated By | Source of Truth |
|-------|---------|------------|-----------------|
| Temp Segment Files | Raw bytes per segment | SegmentWorker | **Primary** (actual bytes on disk) |
| Manifest (JSON) | Segment plan + metadata | Orchestrator (init only) | **Stale** after init |
| SQLite DB | Download + segment metadata | Orchestrator (per operation) | **Authoritative** for state |
| Final Destination | Complete file | FileAssembler | **Final artifact** |

**Consistency Gaps**:

1. **Manifest ↔ DB**: Manifest created once, never updated. DB updated continuously. **Divergence guaranteed**.
2. **Segment Files ↔ DB**: `downloaded_bytes` in DB updated after worker batch. Disk may have more bytes (if crash mid-batch). **Recovery clamps at startup only**.
3. **DB ↔ Final File**: DB says COMPLETED only after assembly + verification. **Consistent if no crash during assembly**.
4. **Manifest ↔ Segment Files**: Manifest has initial `temp_file_path`. If files moved, manifest stale. **Not validated**.

---

## Phase 7: Crash Consistency and Failure Scenario Analysis

### 7.1 Systematic Failure Analysis

| # | Scenario | Expected Property | Current Behavior | Verdict |
|---|----------|-------------------|------------------|---------|
| 1 | Crash during segment download | Completed segments recoverable | ✅ Segment files on disk, DB has progress, recovery clamps to disk | **PASS** |
| 2 | Crash during manifest update | Manifest valid or recoverable | N/A — manifest not updated during download | **N/A** |
| 3 | Crash during DB transaction | DB transactionally consistent | ✅ SQLAlchemy session rollback on exception | **PASS** |
| 4 | Crash during assembly | Existing valid destination protected | ❌ `os.replace` replaces destination; if crash after replace, new file may be partial | **FAIL** |
| 5 | Disk becomes full | Failure detected and propagated | ✅ `ErrorClassifier` detects errno 28 | **PASS** |
| 6 | Destination inaccessible | No false success | ✅ `mkdir` fails, assembler fails, orchestrator marks FAILED | **PASS** |
| 7 | Segment file disappears | Recovery detects missing data | ✅ Recovery sets `downloaded_bytes=0`, `all_parts_valid=False` | **PASS** |
| 8 | Manifest corrupted | Recovery handles safely | ⚠️ `load()` returns `None`, recovery ignores manifest | **PARTIAL** |
| 9 | DB record missing | Recovery doesn't discard valid data | ❌ Orphaned segment files not recovered | **FAIL** |
| 10 | Repeated app restart | Recovery safe and idempotent | ⚠️ DB updated each run (clamp to disk) | **PARTIAL** |
| 11 | Concurrent downloads | Storage ops don't corrupt each other | ✅ Separate temp dirs per download, separate DB sessions | **PASS** |

### 7.2 Critical Failure Modes

#### Mode 1: Assembly Crash After `os.replace()` (Scenario 4)
```
Timeline:
1. Assembler writes .assembling file ✓
2. Size verification passes ✓
3. os.replace(.assembling, final) ✓ (atomic, destination now has new file)
4. CRASH (power loss)
5. Restart → Recovery scans active downloads
6. Download status = ASSEMBLING (not COMPLETED)
7. Recovery sets status = PAUSED, downloaded_bytes = reconciled_total
8. User resumes → Orchestrator runs → Assembly runs again
9. os.replace() overwrites destination with reassembled file
```
**Problem**: If crash occurs **after** `os.replace()` but **before** DB commit to COMPLETED, the destination file exists and is complete, but DB says ASSEMBLING. Recovery will pause it. On resume, it reassembles (wasteful but safe). **However**, if the `.assembling` file was partial and `os.replace()` succeeded (atomic but partial), the destination is corrupted and DB doesn't know.

**Mitigation Needed**: Verify file integrity **before** `os.replace()`, or use a two-phase commit pattern.

#### Mode 2: Orphaned Segment Files (Scenario 9)
```
Timeline:
1. Orchestrator creates segments, saves to DB ✓
2. SegmentWorker downloads segment 0, writes to disk ✓
3. CRASH before segment_repo.update_segment()
4. Restart → Recovery: download in DB (status DOWNLOADING), segment 0 in DB (downloaded_bytes=0)
5. Recovery sees segment file on disk, clamps downloaded_bytes to actual size ✓
6. BUT: If DB record for download was never created (crash before download_repo.save())
7. Segment files exist in .pyidm_temp/<uuid>/ but no DB record
8. Recovery never sees them (only scans active downloads from DB)
9. Temp files leaked forever
```
**Problem**: **No filesystem scan for orphaned temp directories**.

#### Mode 3: Invalid State Transition in Recovery (Section 4.5)
```
Download status = QUEUED (in DB)
Crash
Restart → Recovery.scan_and_reconcile()
dl.status = DownloadStatus.PAUSED (direct assignment, bypassing transition_to())
DownloadStateValidator would reject QUEUED → PAUSED
```
**Problem**: Recovery bypasses domain state machine, creating invalid state.

#### Mode 4: Manifest Path Traversal (Section 3.5)
```
Malicious manifest (or corrupted) contains:
  temp_file_path: "../../../etc/passwd"
Recovery loads manifest (ignored currently)
But if manifest used: Path(temp_file_path).exists() → checks /etc/passwd
SegmentWorker opens file for writing → could overwrite system files
```
**Problem**: **No path validation** on `temp_file_path` from manifest or DB.

---

## Phase 8: Testing Strategy and Missing Coverage

### 8.1 Current Test Coverage

| Component | Test File | Coverage |
|-----------|-----------|----------|
| FileAssembler | `test_segmented_engine.py::test_segmented_download_and_assembly` | Basic assembly, size verification, content verification |
| ManifestStorage | None directly | Indirect via integration tests |
| RecoveryManager | `test_lifecycle_and_queues.py::test_orchestrator_pause_and_recovery` | Basic pause + recovery |
| SQLite Persistence | `test_persistence.py::test_sqlite_persistence_crud` | CRUD, cascade delete, active query |
| SegmentCalculator | `test_domain_models.py::test_segment_calculator` | Partitioning, contiguity, total bytes |
| DownloadValidator | `test_download_backends_and_validator.py` | Size, HTML detection, manifest detection |
| StateValidator | `test_domain_models.py::test_state_validator_transitions` | Valid/invalid transitions |

### 8.2 Missing Test Coverage (Priority Order)

#### File Assembly Tests (Critical)
- [ ] **Missing segments** — assembler raises `FileNotFoundError`
- [ ] **Corrupted segments** — segment file truncated, assembler detects size mismatch
- [ ] **Unexpected segment sizes** — segment larger than byte range
- [ ] **Large files** — >4GB, multi-GB assembly performance
- [ ] **Destination conflicts** — existing file, read-only, symlink
- [ ] **Interrupted assembly** — crash simulation during write, verify `.assembling` cleanup
- [ ] **Atomic replacement** — verify `os.replace` behavior on same/different filesystem
- [ ] **Cleanup behavior** — temp files removed on success, preserved on failure
- [ ] **Incomplete segment assembly** — segment not complete but assembler called (should fail)
- [ ] **Duplicate segment indices** — two segments with same index
- [ ] **Discontinuous ranges** — gap between segments

#### Manifest Tests (High)
- [ ] **Manifest creation** — all fields serialized correctly
- [ ] **Manifest updates** — concurrent saves, atomic replacement
- [ ] **Manifest loading** — valid manifest loads, all fields mapped
- [ ] **Invalid JSON** — malformed JSON returns `None`
- [ ] **Missing fields** — partial manifest returns `None`
- [ ] **Unsupported schema versions** — version field handling
- [ ] **Interrupted writes** — crash during `save()`, `.tmp` cleanup
- [ ] **Concurrent updates** — thread safety
- [ ] **Cleanup** — `delete()` removes manifest and temp dir
- [ ] **Path traversal** — `temp_file_path` with `../` rejected

#### Recovery Tests (Critical)
- [ ] **Normal recovery** — paused download resumes correctly
- [ ] **Missing manifests** — recovery works without manifest
- [ ] **Missing segments** — partial download detected, bytes clamped
- [ ] **Corrupted manifests** — recovery doesn't crash
- [ ] **DB/Manifest inconsistencies** — DB used as source of truth
- [ ] **Interrupted assembly** — `.assembling` file detected and handled
- [ ] **Repeated recovery** — idempotent, no duplicate state changes
- [ ] **Duplicate recovery prevention** — same download not recovered twice
- [ ] **Orphaned segment files** — filesystem scan finds and recovers
- [ ] **Invalid state transitions** — QUEUED/INSPECTING/RESUMING/VERIFYING/ASSEMBLING handled correctly

#### Database Tests (High)
- [ ] **Initialization** — schema created, pragmas applied
- [ ] **CRUD Operations** — all repository methods
- [ ] **Transactions** — rollback on exception
- [ ] **Concurrent Access** — multiple threads writing
- [ ] **Repository Correctness** — query results match expectations
- [ ] **Mapper Correctness** — round-trip entity ↔ model
- [ ] **Schema Migrations** — version handling (when added)
- [ ] **Invalid Records** — constraint violations handled
- [ ] **Persistence Across Restarts** — data survives process restart

---

## Phase 9: Performance and Resource Management

### 9.1 Resource Usage Analysis

| Resource | Current Usage | Scaling Concern |
|----------|---------------|-----------------|
| Memory (Assembler) | 64KB buffer × 1 | ✅ Constant |
| Memory (SegmentWorker) | 64KB buffer × workers | ✅ Bounded by `max_workers` |
| Memory (DB) | 64MB cache + 256MB mmap | ✅ Configurable |
| File Descriptors | 2 per worker + DB connections | ⚠️ `max_workers=16` → ~32 FDs + DB |
| Temp Disk Space | Full download size in `.part` files | ⚠️ No quota, no cleanup on cancel |
| DB Connections | 1 per thread (NullPool) | ⚠️ High thread count = many connections |
| CPU | Minimal (I/O bound) | ✅ |

### 9.2 Identified Performance Issues

| Issue | Location | Impact |
|-------|----------|--------|
| Manifest not updated during download | `Orchestrator.run()` | Recovery must re-scan disk; manifest useless for progress |
| `segment_repo.save_all()` called after all workers complete | `Orchestrator.run()` line 271 | Progress not persisted incrementally; crash loses all progress since last save |
| `download_repo.save()` called frequently | Multiple locations | Each call = new session + commit; could batch |
| No temp storage quota | `JsonManifestStorage` | Runaway downloads fill disk |
| `NullPool` creates connection per operation | `database.py` | Connection overhead under high concurrency |
| No `fsync()` on critical writes | `FileAssembler`, `JsonManifestStorage` | Data loss on power failure |
| Segment file verification only at startup | `RecoveryManager`, `Orchestrator` (line 162-172) | Corrupted segments not detected during download |

### 9.3 Recovery Performance

| Metric | Current | Concern |
|--------|---------|---------|
| Startup Scan Time | O(active_downloads × segments) | Linear in incomplete downloads |
| Disk Stat Calls | 1 per segment | Slow on HDD with many segments |
| DB Queries | 1 per download + 1 per download for segments | N+1 query pattern |

---

## Phase 10: Security and Reliability Audit

### 10.1 Filesystem Security

| Vulnerability | Location | Severity | Exploit Scenario |
|---------------|----------|----------|------------------|
| Path Traversal via `temp_file_path` | `SegmentRecord.temp_file_path`, `DownloadSegment.temp_file_path` | **CRITICAL** | Malicious manifest/DB record → `../../../etc/passwd` → SegmentWorker writes to system file |
| Unsafe `temp_file_path` from Manifest | `JsonManifestStorage.load()` → `SegmentRecord(**s)` | **CRITICAL** | No validation on deserialized path |
| Symlink Following | `Path.exists()`, `Path.stat()` | **HIGH** | Symlink in temp dir → arbitrary file read/write |
| Unsafe Filename in Destination | `Download.filename` from user input | **MEDIUM** | `../../../evil.exe` → `FilenameResolver.sanitize()` mitigates but not used everywhere |
| Temp Directory Predictable | `.pyidm_temp/<uuid>/` | **LOW** | UUID v4 — 122 bits entropy, acceptable |

### 10.2 Reliability Issues

| Issue | Location | Severity |
|-------|----------|----------|
| Recovery bypasses state machine | `RecoveryManager.scan_and_reconcile()` line 80 | **CRITICAL** |
| Manifest ignored during recovery | `RecoveryManager.scan_and_reconcile()` line 45 | **HIGH** |
| No unique constraint on segment_index | `DownloadSegmentModel` | **HIGH** |
| Assembly doesn't verify segment completeness | `FileAssembler.assemble()` | **HIGH** |
| No integrity verification (checksum) | `FileAssembler`, `DownloadValidator` | **MEDIUM** |
| Manifest not updated during download | `Orchestrator.run()` | **MEDIUM** |
| JSON decode failure silent | `ModelMapper.to_download_entity()` | **MEDIUM** |
| No filesystem scan for orphans | `RecoveryManager` | **MEDIUM** |
| Concurrent manifest writes unsafe | `JsonManifestStorage.save()` | **LOW** |

---

## Phase 11: Architectural Findings and Implementation Plan

### 11.1 Current Architecture Summary

| Component | Responsibility | Correctly Implemented | Architectural Weaknesses |
|-----------|----------------|----------------------|--------------------------|
| **FileAssembler** | Atomic segment concatenation | Streaming copy, size verification, atomic rename | No segment completeness check, no checksum, no concurrent protection |
| **JsonManifestStorage** | Persist segment plan for recovery | Atomic write, rich metadata | Not updated during download, no validation, path traversal risk |
| **RecoveryManager** | Startup crash reconciliation | Disk clamping, DB update | Ignores manifest, invalid state transitions, no orphan scan |
| **SQLite Persistence** | Durable download/segment state | WAL mode, proper models, repositories, mappers | No unique constraint on segment_index, no status CHECK, silent JSON errors |
| **Orchestrator** | Download lifecycle coordination | Clear phases, proper error handling | Manifest save only at init, progress persistence batched |
| **SegmentWorker** | Per-segment download | Streaming, resume, retry, pause | No manifest updates, progress only via callback |

### 11.2 Dependency and Data Flow Diagrams

#### 11.2.1 Node 6 Component Relationships

```mermaid
graph TD
    subgraph "Node 6: File Assembly, Storage & Persistence"
        FA[FileAssembler]
        MS[JsonManifestStorage]
        RM[RecoveryManager]
        DB[SQLite Persistence]
        DR[SqlDownloadRepository]
        SR[SqlSegmentRepository]
        MM[ModelMapper]
        DM[DownloadModel]
        SM[DownloadSegmentModel]
    end

    subgraph "Engine Layer"
        ORCH[DownloadOrchestrator]
        SW[SegmentWorker]
        WP[WorkerPool]
        SC[SegmentCalculator]
        DV[DownloadValidator]
    end

    subgraph "Domain Layer"
        DL[Download Entity]
        SG[DownloadSegment Entity]
        BR[ByteRange VO]
        SV[StateValidator]
    end

    ORCH --> FA
    ORCH --> MS
    ORCH --> DR
    ORCH --> SR
    ORCH --> SC
    ORCH --> DV
    ORCH --> WP
    WP --> SW
    SW --> SG
    DR --> MM
    SR --> MM
    MM --> DM
    MM --> SM
    RM --> DR
    RM --> SR
    RM --> MS
    FA --> SG
    MS --> SG
```

#### 11.2.2 File Assembly Lifecycle

```mermaid
sequenceDiagram
    participant ORCH as DownloadOrchestrator
    participant FA as FileAssembler
    participant FS as Filesystem
    participant DB as Database

    ORCH->>ORCH: Verify all segments complete
    ORCH->>DB: status = ASSEMBLING
    ORCH->>FA: assemble(segments, final_path, total_size)
    FA->>FS: Create .assembling temp file
    loop For each segment (sorted)
        FA->>FS: Read segment_XXX.part
        FA->>FS: Write to .assembling
    end
    FA->>FS: stat(.assembling) → actual_size
    alt actual_size != total_size
        FA->>FS: unlink(.assembling)
        FA-->>ORCH: ValueError
    else
        FA->>FS: os.replace(.assembling, final_path)
        FA-->>ORCH: final_path
    end
    ORCH->>DV: validate(download, final_path)
    alt validation fails
        ORCH->>DB: status = FAILED
    else
        ORCH->>FS: unlink segment_XXX.part files
        ORCH->>MS: delete manifest
        ORCH->>DB: status = COMPLETED
    end
```

#### 11.2.3 Manifest Persistence Lifecycle

```mermaid
stateDiagram-v2
    [*] --> Created: Orchestrator creates segments
    Created --> Saved: manifest_storage.save()
    Saved --> Stale: SegmentWorker downloads (manifest NOT updated)
    Stale --> Loaded: RecoveryManager.load()
    Loaded --> Ignored: Recovery uses DB + disk instead
    Saved --> Deleted: Orchestrator completes download
    Deleted --> [*]
```

#### 11.2.4 Recovery Lifecycle

```mermaid
sequenceDiagram
    participant MAIN as main()
    participant RM as RecoveryManager
    participant DR as DownloadRepository
    participant SR as SegmentRepository
    participant MS as ManifestStorage
    participant FS as Filesystem
    participant DB as Database

    MAIN->>RM: scan_and_reconcile()
    RM->>DR: get_active() → [Download...]
    loop For each active download
        RM->>MS: load(download_id) → manifest (IGNORED)
        RM->>SR: get_by_download_id() → [Segment...]
        alt No segments
            RM->>DB: download.status = PENDING, downloaded_bytes = 0
        else
            loop For each segment
                RM->>FS: segment.temp_file_path.exists()?
                alt Exists
                    RM->>FS: stat() → actual_size
                    RM->>DB: segment.downloaded_bytes = min(actual, range.length)
                else Missing
                    RM->>DB: segment.downloaded_bytes = 0
                end
            end
            RM->>DB: download.downloaded_bytes = sum(segments)
            RM->>DB: download.status = PAUSED (BYPASSING STATE MACHINE)
        end
    end
    RM-->>MAIN: [RecoveryCandidate...]
```

#### 11.2.5 SQLite Persistence Flow

```mermaid
sequenceDiagram
    participant ORCH as Orchestrator
    participant DR as SqlDownloadRepository
    participant SR as SqlSegmentRepository
    participant MM as ModelMapper
    participant SESSION as SQLAlchemy Session
    participant DB as SQLite (WAL)

    ORCH->>DR: save(download)
    DR->>MM: to_download_model(download)
    MM-->>DR: DownloadModel
    DR->>SESSION: merge(model)
    DR->>SESSION: commit()
    SESSION->>DB: INSERT/UPDATE (WAL)

    ORCH->>SR: save_all(segments)
    loop For each segment
        SR->>MM: to_segment_model(segment)
        MM-->>SR: DownloadSegmentModel
        SR->>SESSION: merge(model)
    end
    SR->>SESSION: commit()
    SESSION->>DB: INSERT/UPDATE segments (WAL)
```

#### 11.2.6 Orchestrator Integration

```mermaid
graph LR
    ORCH[DownloadOrchestrator] -->|1. Inspect| HTTP[HttpStreamClient]
    ORCH -->|2. Segment| SC[SegmentCalculator]
    ORCH -->|3. Persist Plan| MS[JsonManifestStorage]
    ORCH -->|4. Persist Segments| SR[SqlSegmentRepository]
    ORCH -->|5. Download| WP[WorkerPool]
    WP --> SW[SegmentWorker]
    SW -->|Stream| HTTP
    SW -->|Progress| PA[ProgressAggregator]
    PA -->|Throttled| PR[ProgressReporter]
    ORCH -->|6. Assemble| FA[FileAssembler]
    FA -->|Read| SEG[Segment Files]
    FA -->|Write| ASM[.assembling]
    FA -->|Atomic Replace| DEST[Final File]
    ORCH -->|7. Verify| DV[DownloadValidator]
    ORCH -->|8. Complete| DR[SqlDownloadRepository]
    ORCH -->|9. Cleanup| MS
    ORCH -->|9. Cleanup| SEG
```

### 11.3 Findings Summary

| ID | Severity | Component | Location | Root Cause | Technical Impact |
|----|----------|-----------|----------|------------|------------------|
| N6-01 | **CRITICAL** | RecoveryManager | `scan_and_reconcile()` line 80 | Direct `dl.status = PAUSED` bypasses `transition_to()` | Invalid state machine state; QUEUED/INSPECTING/RESUMING/VERIFYING/ASSEMBLING → PAUSED not allowed |
| N6-02 | **CRITICAL** | FileAssembler | `assemble()` line 33-45 | No check for `seg.is_complete` before assembly | Incomplete segments partially copied → corrupted output file that passes size check |
| N6-03 | **CRITICAL** | ManifestStorage | `load()` line 64-84 | No validation on deserialized `SegmentRecord` | Path traversal via `temp_file_path`; negative `downloaded_bytes`; type confusion |
| N6-04 | **CRITICAL** | Models | `DownloadSegmentModel` | No unique constraint on `(download_id, segment_index)` | Duplicate segment indices → assembly corruption, data loss |
| N6-05 | **HIGH** | RecoveryManager | `scan_and_reconcile()` line 45 | Manifest loaded but ignored | Recovery inconsistent with manifest; wasted I/O |
| N6-06 | **HIGH** | Orchestrator | `run()` line 271 | `segment_repo.save_all()` only after all workers complete | Crash during download loses all progress since start |
| N6-07 | **HIGH** | FileAssembler | `assemble()` line 55 | No integrity verification (checksum/hash) | Corrupted download (HTML error page) passes if size matches |
| N6-08 | **HIGH** | ManifestStorage | `save()` line 53-58 | No file locking for concurrent writes | Manifest corruption under concurrent access |
| N6-09 | **HIGH** | RecoveryManager | `scan_and_reconcile()` | No scan for orphaned temp directories | Segment files leaked forever if DB record missing |
| N6-10 | **MEDIUM** | ModelMapper | `to_download_entity()` line 62-67 | JSON decode error → empty dict (silent) | Custom headers lost without warning |
| N6-11 | **MEDIUM** | Models | `DownloadModel.status` | No CHECK constraint on status values | Invalid status strings persistable |
| N6-12 | **MEDIUM** | Orchestrator | `run()` line 200-228 | Manifest created once, never updated | Manifest useless for progress tracking |
| N6-13 | **MEDIUM** | FileAssembler | `assemble()` line 26-28 | `.assembling` file in same dir as destination | Fails if destination on different filesystem |
| N6-14 | **LOW** | JsonManifestStorage | `load()` line 83 | Broad `except Exception` returns `None` | Corrupted manifest indistinguishable from missing |
| N6-15 | **LOW** | Database | `NullPool` | New connection per session | Connection overhead under high concurrency |
| N6-16 | **INFO** | SegmentRepository | `update_segment()` | Doesn't update `temp_file_path` or `started_at` | Incomplete persistence if these change |

### 11.4 File-by-File Audit

#### `app/engine/assembly/file_assembler.py`

| Aspect | Status |
|--------|--------|
| Responsibilities | Atomic segment concatenation with size verification |
| Correctly Implemented | Streaming copy, sorted segments, atomic rename, cleanup on error, size verification |
| Weaknesses | No segment completeness check, no checksum, no concurrent assembly protection, `.assembling` in destination dir |
| Required Changes | 1. Add `seg.is_complete` validation before copy<br>2. Add optional checksum verification<br>3. Use system temp dir for `.assembling` file<br>4. Add file locking for concurrent protection |

#### `app/infrastructure/filesystem/manifest_storage.py`

| Aspect | Status |
|--------|--------|
| Responsibilities | JSON manifest persistence for crash recovery |
| Correctly Implemented | Atomic write via `.tmp`, rich metadata schema, dataclass serialization |
| Weaknesses | No validation on load, not updated during download, no file locking, path traversal risk, no schema versioning |
| Required Changes | 1. Add strict validation in `load()`<br>2. Add `update_segment_progress()` method<br>3. Add file locking (fcntl/portalocker)<br>4. Validate `temp_file_path` is within temp dir<br>5. Add schema version field |

#### `app/engine/recovery/recovery_manager.py`

| Aspect | Status |
|--------|--------|
| Responsibilities | Startup crash reconciliation of DB, manifest, and filesystem |
| Correctly Implemented | Disk clamping, segment verification, candidate reporting |
| Weaknesses | Ignores manifest, invalid state transitions, no orphan scan, not idempotent |
| Required Changes | 1. Use `transition_to()` for state changes<br>2. Integrate manifest data in reconciliation<br>3. Add filesystem scan for orphaned temp dirs<br>4. Make idempotent (check before update)<br>5. Handle ASSEMBLING state specially (check `.assembling` file) |

#### `app/infrastructure/persistence/database.py`

| Aspect | Status |
|--------|--------|
| Responsibilities | SQLite engine creation, pragma configuration, session factory |
| Correctly Implemented | WAL mode, appropriate pragmas, NullPool for thread safety |
| Weaknesses | No connection pooling optimization, no shutdown hook |
| Required Changes | 1. Consider `QueuePool` with `max_overflow=0` for connection reuse<br>2. Add engine disposal on app shutdown |

#### `app/infrastructure/persistence/models.py`

| Aspect | Status |
|--------|--------|
| Responsibilities | SQLAlchemy ORM models for downloads and segments |
| Correctly Implemented | Proper types, FK with cascade, indexes, check constraint on byte order |
| Weaknesses | No unique constraint on `(download_id, segment_index)`, no CHECK on status, no schema version |
| Required Changes | 1. Add `UniqueConstraint("download_id", "segment_index")`<br>2. Add `CheckConstraint("status IN (...)")`<br>3. Add schema version table for migrations |

#### `app/infrastructure/persistence/repositories.py`

| Aspect | Status |
|--------|--------|
| Responsibilities | CRUD operations for downloads and segments |
| Correctly Implemented | Proper session management, merge for upserts, correct queries |
| Weaknesses | `update_segment` doesn't update all fields, no batch operations |
| Required Changes | 1. Update `update_segment` to include `temp_file_path`, `started_at`<br>2. Add `update_segments_batch()` for performance<br>3. Add `get_by_id_with_segments()` eager loading |

#### `app/infrastructure/persistence/mappers.py`

| Aspect | Status |
|--------|--------|
| Responsibilities | Bidirectional mapping between domain entities and ORM models |
| Correctly Implemented | Complete field mapping, proper enum/datetime conversion |
| Weaknesses | Silent JSON decode failure, no validation |
| Required Changes | 1. Log warning on JSON decode failure<br>2. Add validation for critical fields |

### 11.5 Prioritized Implementation Plan

#### Phase 1: Critical Correctness Fixes (Week 1-2)

| # | Change | File | Why | Dependent Files | Regression Risk | Tests Required |
|---|--------|------|-----|-----------------|-----------------|----------------|
| 1 | Add `seg.is_complete` validation in assembler | `file_assembler.py` | Prevents corrupted output from incomplete segments | `orchestrator.py` (calls assembler) | Low — adds validation | Assembly with incomplete segment fails |
| 2 | Fix recovery state transitions | `recovery_manager.py` | Uses `transition_to()` instead of direct assignment | `state_validator.py`, `download.py` | Medium — changes recovery behavior | Recovery from QUEUED/INSPECTING/RESUMING/VERIFYING/ASSEMBLING |
| 3 | Add manifest validation on load | `manifest_storage.py` | Prevents path traversal, type confusion | `orchestrator.py`, `recovery_manager.py` | Low — stricter loading | Malformed manifest rejected |
| 4 | Add unique constraint on segment_index | `models.py` | Prevents duplicate segments | `repositories.py`, `mappers.py` | Medium — schema change | Duplicate segment insert fails |
| 5 | Add CHECK constraint on status | `models.py` | Prevents invalid status values | `repositories.py` | Low — schema change | Invalid status insert fails |

#### Phase 2: Crash Consistency & Recovery Hardening (Week 2-3)

| # | Change | File | Why | Dependent Files | Regression Risk | Tests Required |
|---|--------|------|-----|-----------------|-----------------|----------------|
| 6 | Integrate manifest in recovery | `recovery_manager.py` | Uses manifest as additional source of truth | `manifest_storage.py` | Medium — changes reconciliation logic | DB/manifest inconsistency scenarios |
| 7 | Add orphaned temp dir scan | `recovery_manager.py` | Recovers segment files without DB record | `manifest_storage.py` | Low — additive | Orphaned segments recovered |
| 8 | Add incremental progress persistence | `orchestrator.py` | Saves segment progress during download, not just at end | `repositories.py` | Medium — more DB writes | Crash during download preserves progress |
| 9 | Update manifest during download | `orchestrator.py`, `manifest_storage.py` | Keeps manifest in sync for recovery | `manifest_storage.py` | Medium — new manifest updates | Manifest reflects actual progress |
| 10 | Add file locking for manifest | `manifest_storage.py` | Prevents concurrent write corruption | — | Low — internal | Concurrent manifest saves |

#### Phase 3: Integrity & Security Hardening (Week 3-4)

| # | Change | File | Why | Dependent Files | Regression Risk | Tests Required |
|---|--------|------|-----|-----------------|-----------------|----------------|
| 11 | Add checksum verification | `file_assembler.py`, `download_validator.py` | Detects corrupted downloads (HTML error pages) | `orchestrator.py` | Medium — new dependency | Corrupted download rejected |
| 12 | Validate `temp_file_path` in manifest/DB | `manifest_storage.py`, `repositories.py` | Prevents path traversal | `segment_worker.py` | Low — validation only | Path traversal attempt rejected |
| 13 | Use system temp for `.assembling` | `file_assembler.py` | Works across filesystem boundaries | `orchestrator.py` | Low — temp file location | Assembly on different filesystem |
| 14 | Fix JSON decode silent failure | `mappers.py` | Logs warning, preserves headers if possible | — | Low — logging only | Corrupted headers logged |

#### Phase 4: Performance & Reliability Improvements (Week 4-5)

| # | Change | File | Why | Dependent Files | Regression Risk | Tests Required |
|---|--------|------|-----|-----------------|-----------------|----------------|
| 15 | Add batch segment updates | `repositories.py` | Reduces DB round-trips | `orchestrator.py` | Low — internal optimization | High-concurrency download performance |
| 16 | Add connection pooling | `database.py` | Reduces connection overhead | — | Medium — pool config | Connection count under load |
| 17 | Add `fsync()` on critical writes | `file_assembler.py`, `manifest_storage.py` | Durability on power loss | — | Low — performance cost | Power loss simulation |
| 18 | Add temp storage quota | `manifest_storage.py`, `orchestrator.py` | Prevents disk exhaustion | — | Medium — new limit | Quota enforcement |

#### Phase 5: Testing & Documentation (Week 5-6)

| # | Change | File | Why | Tests Required |
|---|--------|------|-----|----------------|
| 19 | Comprehensive assembly tests | `tests/integration/test_segmented_engine.py` | Cover all failure modes | 10+ new test cases |
| 20 | Manifest tests | `tests/unit/test_manifest_storage.py` (new) | Validation, concurrency, security | 8+ new test cases |
| 21 | Recovery tests | `tests/integration/test_recovery.py` (new) | All inconsistency scenarios | 10+ new test cases |
| 22 | Database constraint tests | `tests/integration/test_persistence.py` | Unique constraint, CHECK constraint | 5+ new test cases |
| 23 | Security tests | `tests/unit/test_security.py` (new) | Path traversal, symlink, validation | 6+ new test cases |

---

## Conclusion

Node 6 demonstrates **strong architectural foundations** with clean layer separation, proper domain modeling, and thoughtful use of SQLite WAL mode. However, **critical correctness gaps** exist in:

1. **Assembly validation** — incomplete segments can produce corrupted output
2. **Recovery state machine** — invalid transitions bypass domain invariants
3. **Manifest validation** — path traversal and type confusion vulnerabilities
4. **Database constraints** — missing unique and check constraints
5. **Progress persistence** — batched saves lose progress on crash

The **remediation plan** addresses these in priority order, starting with critical correctness fixes that prevent data corruption and security vulnerabilities, followed by crash consistency hardening, integrity verification, and performance improvements. Each phase includes specific test requirements to prevent regression.

**Estimated Effort**: 5-6 weeks for full implementation with comprehensive test coverage.

**Risk Assessment**: Phase 1 changes are low-risk and high-impact. Phase 2-3 changes modify core recovery and persistence logic — require careful testing. Phase 4-5 are optimizations and test infrastructure.

---

*Report generated by automated architectural audit. All findings based on static analysis of PyIDM codebase as of 2026-12-19.*