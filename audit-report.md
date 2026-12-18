# PyIDM — Root Cause Analysis Report: Video Download Failures

**Document type:** Engineering post-mortem / defect analysis
**Scope:** `base.py`, `factory.py`, `hls_dash.py`, `youtube.py`, `orchestrator.py`, `overlay.js`, `overlay_manager.js`, `service_worker.js`, `sniffer.js`, `vimeo_adapter.js`, `youtube_adapter.js`
**Symptom under investigation:** Downloads of YouTube and other media-streaming sites fail consistently (immediate rejection, silent hang, or opaque "failed" status).

---

## 1. Executive Summary

The download pipeline is conceptually sound — a factory selects a specialized backend (YouTube / HLS / DASH) or falls back to a segmented progressive engine — but **multiple independent defects compound across the JS content-script layer, the service worker, the Python orchestrator, and the backends**. No single bug explains all failures; instead, four distinct failure chains exist, and the most common user-visible paths hit at least two of them.

The single highest-impact defect is a **client-side contract violation**: the site adapters (`youtube_adapter.js`, `vimeo_adapter.js`) omit the `mediaType` field on the majority of emitted `MediaOption`s, while `overlay.js` refuses to dispatch any option whose `mediaType` is not in `DOWNLOADABLE_STREAM_TYPES`. This causes near-total client-side rejection of YouTube adaptive/progressive formats before any request reaches the desktop app. The two adapters that *do* set `mediaType` (YouTube HLS fallback and YouTube page fallback) then hit separate Python-side defects (ffmpeg deadlock / missing headers; yt-dlp `outtmpl` mishandling).

**Severity distribution:**

| Severity | Count | Impact |
|---|---|---|
| 🔴 Critical | 5 | Directly cause download failure or hang on primary paths |
| 🟠 High | 6 | Cause silent data loss, wrong file output, or lost metadata |
| 🟡 Medium | 7 | Cause edge-case failures, corruption on resume, or poor diagnostics |

---

## 2. Failure Chains (end-to-end traces)

### Chain A — YouTube adaptive/progressive format (most common user action)

1. `youtube_adapter.js::extract()` → `toCandidate()` emits objects **without `mediaType`**.
2. `overlay.js::dispatchOption()` evaluates `DOWNLOADABLE_STREAM_TYPES.has(option.mediaType)` → `has(undefined)` → `false`.
3. Overlay sets pill state `FAILED` with `"Unsupported media type."` and `REQUEST_REJECTED`. **No network call is made.**
4. User sees "Request rejected ✕" and a banner. Desktop never sees the download.

**Root cause:** Defect C1 (§3.1).

### Chain B — YouTube HLS manifest (`hlsManifestUrl` fallback)

1. Adapter emits `{ mediaType: "HLS", url: sd.hlsManifestUrl }` — this one *does* pass the overlay gate.
2. `factory.py::select()` → `media_type == "HLS"` → `HLSBackend`.
3. `_run_ffmpeg()` builds `ffmpeg -y -i <url> -c copy <final_path>` with:
   - **no `-protocol_whitelist`** → ffmpeg 4.x+ rejects `https` (`Protocol 'https' not on whitelist 'file,crypto,data'`),
   - **no headers/cookies** → googlevideo 403,
   - **`stderr=PIPE` never drained during execution** → on streams producing >64 KB of stderr (all real streams), the pipe buffer fills and **ffmpeg blocks forever**. The `while proc.poll() is None` loop spins on `cancel_event.wait(0.25)`.
4. Download appears to hang until user cancels; cancel path calls `proc.terminate()`, which may raise `TimeoutExpired`.

**Root causes:** Defects C3.1, C3.2, C3.3, C3.6 (§3.3).

### Chain C — YouTube page URL fallback (`mediaType: "YOUTUBE"`, yt-dlp path)

1. Overlay accepts (`DOWNLOADABLE_STREAM_TYPES` includes `"YOUTUBE"`).
2. `factory.py` → `YouTubeBackend` (`media_type == "YOUTUBE"` branch).
3. `youtube.py::execute()`:
   - `outtmpl = str(download.final_path)` — passed as a **template**, not a literal path. yt-dlp interprets `%` sequences (e.g. `100%` in filename → `OutTemplateError`), and appends the real extension → `file.mp4.mp4` or `file.mp4.webm`.
   - `merge_output_format: "mp4"` requires **ffmpeg on PATH**; never checked here (unlike `hls_dash.py`). On machines without ffmpeg → `DownloadError: ffmpeg not found`.
   - `progress_hooks` mutates `download.downloaded_bytes`/`total_size` but **never calls `progress_reporter`** → UI shows nothing until completion.
4. Orchestrator calls `DownloadValidator.validate(download, download.final_path)` — file is at a different path, so `validation.ok == False`.
5. `raise RuntimeError(validation.reason)` → caught by `except Exception` → `mark_failed(str(ex), cat)` — **traceback not logged**, failure reason opaque.

**Root causes:** Defects C1.1–C1.5, C2.1, C5.6 (§3.1, §3.2, §3.5).

### Chain D — googlevideo progressive/adaptive URL via progressive engine

1. Sniffer records a `googlevideo.com` URL (or adapter emits one). `factory.py::select()`:
   - `host` is `rr1---sn-....googlevideo.com` → not in `_YOUTUBE_HOSTS` → YouTube branch skipped.
   - URL does not end in `.m3u8`/`.mpd` → HLS/DASH branches skipped.
   - Returns `None` → progressive engine.
2. Progressive engine (not shown) downloads a **video-only** stream — no audio muxing, `companion_audio_url` ignored entirely (no backend handles `PROGRESSIVE + companion_audio_url`).
3. `total_size` unknown until completion (set only after `final_path.stat().st_size`), so `ProgressAggregator` reports `0%`/`NaN%` throughout. On crash, no `.part` resume because YouTube path skips the segmentation/resume machinery.

**Root causes:** Defects C4.1–C4.4, C5.1, C5.3 (§3.4, §3.5).

### Chain E — Sniffer misses YouTube manifests and progressive `videoplayback`

1. `sniffer.js::CHUNK_PATTERNS` includes `\/videoplayback\?.*[?&]sq=\d+`. YouTube's progressive `itag=18` URLs typically carry `sq=0` → **dropped**.
2. `MANIFEST_URL_RE = /\.(m3u8|mpd)(\?.*)?$/i` requires `.m3u8` at end; YouTube `hls_variant` URLs carry query params (`.../index.m3u8?...`) — the `(\?.*)?$` handles that, but `MANIFEST_PATH_RE = /\/manifest\/(hls|dash)(\/|\?|$)/i` requires `hls` immediately followed by `/`, `?`, or end; `hls_variant` fails. So YouTube HLS is only caught if the URL literally ends `.m3u8`.
3. Result: fewer sniffed candidates; adapter must compensate (it does for YouTube page, but not for all cases).

**Root causes:** Defects C11.1, C11.2 (§3.11).

---

## 3. Detailed Findings

### 3.1 🔴 C1 — `youtube_adapter.js` / `vimeo_adapter.js`: missing `mediaType` on emitted candidates

**Location:** `youtube_adapter.js::toCandidate()` (lines ~93–115); `vimeo_adapter.js` progressive loop (~line 75).

**Evidence (youtube):**
```js
return {
  playerId,
  url: f.url,
  mimeType: mime,
  codecs,
  width: f.width,
  height: f.height,
  bitrate: f.averageBitrate || f.bitrate,
  frameRate: f.fps,
  sizeBytes: f.contentLength ? parseInt(f.contentLength, 10) : null,
  durationSec: ...,
  resourceType: isAudio ? "audio" : adaptive ? "video" : "combined",
  qualityHint: f.qualityLabel || null,
  title,
  isDrm: drmWide || Boolean(f.drmFamilies && f.drmFamilies.length),
  verified: true,
  variant: { kind: "youtube-itag", itag: f.itag || null, video_id: videoId },
};
```
No `mediaType` property. Only the HLS fallback (`mediaType: "HLS"`) and the page fallback (`mediaType: "YOUTUBE"`) set it.

**Consumer:** `overlay.js`:
```js
const DOWNLOADABLE_STREAM_TYPES = new Set(["PROGRESSIVE", "HLS", "DASH", "YOUTUBE"]);
...
if (!DOWNLOADABLE_STREAM_TYPES.has(option.mediaType) || !U.isHttpUrl(option.url)) {
  this.setState(PILL_STATES.FAILED, "Unsupported media type.", { errorCode: "REQUEST_REJECTED" });
  return;
}
```
`Set.has(undefined) === false` → immediate rejection.

**Also in `vimeo_adapter.js`:** the progressive loop emits `{ playerId, url, mimeType, width, height, frameRate, qualityHint, resourceType, durationSec, title, isDrm, verified, variant }` — no `mediaType`. Only the HLS branch sets `mediaType: "HLS"`.

**Fix:**
- `youtube_adapter.js::toCandidate`: add `mediaType: "PROGRESSIVE"`.
- `vimeo_adapter.js` progressive loop: add `mediaType: "PROGRESSIVE"`.

**Related (C1.5):** `youtube.py::_progress_hook` mutates `download.downloaded_bytes` and `download.total_size` but never calls `progress_reporter.report_progress(...)` — the reporter passed into `execute()` is completely ignored by both `YouTubeBackend` and `_run_ffmpeg`. During a long download the overlay shows `SENDING`/`ACCEPTED` then nothing.

**Related (C1.1):** `outtmpl = str(download.final_path)` — yt-dlp treats this as a template. Must use `%(ext)s` in a temp directory and rename after. Passing a literal `.mp4` path produces `file.mp4.mp4`/`file.mp4.webm` or raises `OutTemplateError` if the filename contains `%`.

**Related (C1.2):** `merge_output_format: "mp4"` needs ffmpeg; `hls_dash.py` checks `shutil.which("ffmpeg")` but `youtube.py` does not.

**Related (C1.4):** no `final_path` existence/size verification after `ydl.download()`; `return not cancel_event.is_set()` is the only check.

---

### 3.2 🔴 C2 — `orchestrator.py`: `DownloadValidator` opaque failure & swallowed tracebacks

**Location:** `orchestrator.py` (backend path ~lines 96–113; progressive path ~lines 253–261; `except Exception` block at end).

**Evidence:**
```python
validation = DownloadValidator.validate(self.download, self.download.final_path)
if not validation.ok:
    raise RuntimeError(validation.reason)
```
and
```python
except Exception as ex:
    cat = ErrorClassifier.classify(ex)
    self.download.mark_failed(str(ex), cat)
    self.download_repo.save(self.download)
    if self.progress_reporter:
        self.progress_reporter.report_error(self.download.id, str(ex))
    return False
```

- Only `str(ex)` is persisted; `logger.exception(...)` is never called. A `KeyError` inside yt-dlp is indistinguishable from an HTTP 403 in logs.
- The validator's `reason` is not differentiated (file missing vs. zero-size vs. size mismatch), so `ErrorClassifier.classify` cannot produce actionable categories.
- `DownloadValidator.validate` is invoked twice on the progressive path (after assemble, and implicitly by the orchestrator's `.exists()` check at completion).

**Fix:** log full traceback with `logger.exception`; make validator distinguish `FILE_MISSING`, `SIZE_ZERO`, `SIZE_MISMATCH`; pass those categories to `ErrorClassifier`.

---

### 3.3 🔴 C3 — `hls_dash.py::_run_ffmpeg`: four independent defects

**Location:** `hls_dash.py` lines ~13–47.

**C3.1 — Missing `-map` for companion audio.** With two inputs, ffmpeg default stream selection picks one video + one audio but fails or misselects on DASH video-only + audio-only; must be explicit:
```python
cmd = [ffmpeg_bin, "-y", "-i", download.url.raw,
       "-i", download.companion_audio_url,
       "-map", "0:v:0", "-map", "1:a:0",
       "-c", "copy", "-movflags", "+faststart",
       str(download.final_path)]
```
Without companion audio: `-map 0` to copy all streams.

**C3.2 — Missing `-protocol_whitelist` for HLS.** ffmpeg 4.x+ rejects `https` on HLS without:
```python
"-protocol_whitelist", "file,http,https,tcp,tls,crypto"
```
This is a common cause of "HLS fails every time."

**C3.3 — `stderr=subprocess.PIPE` never drained → deadlock.** The `while proc.poll() is None` loop only reads stderr *after* exit (`proc.stderr.read()` at line ~45). ffmpeg writes continuous progress to stderr; the 64 KB pipe buffer fills and ffmpeg blocks. The loop spins on `cancel_event.wait(0.25)` indefinitely. Long downloads appear to hang; cancel is required. **This is likely the most misdiagnosed failure** — it is not a failure but a deadlock.

**C3.4 — `proc.terminate(); proc.wait(timeout=5)` can raise `TimeoutExpired`** and leave a zombie; use `proc.kill()` on timeout, wrapped in try/except.

**C3.5 — `kind` parameter unused** except in the error string; HLS vs DASH need different flags.

**C3.6 — No `-user_agent` / `custom_headers`.** `download.custom_headers` exists on the entity but is never passed. Many CDNs (including googlevideo) 403 ffmpeg's default UA. Add `-headers "Key: Value\r\n"` and/or `-user_agent`.

**Fix sketch:**
```python
import tempfile, threading
stderr_file = tempfile.TemporaryFile(mode="w+")
cmd = [ffmpeg_bin, "-nostdin", "-loglevel", "error", "-y"]
if download.custom_headers:
    cmd += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in download.custom_headers.items())]
if kind == "HLS":
    cmd += ["-protocol_whitelist", "file,http,https,tcp,tls,crypto"]
cmd += ["-i", download.url.raw]
if download.companion_audio_url:
    cmd += ["-i", download.companion_audio_url, "-map", "0:v:0", "-map", "1:a:0"]
else:
    cmd += ["-map", "0"]
cmd += ["-c", "copy", "-movflags", "+faststart", str(download.final_path)]
proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=stderr_file, text=True)
try:
    while proc.poll() is None:
        if cancel_event.is_set():
            proc.terminate()
            try: proc.wait(timeout=5)
            except subprocess.TimeoutExpired: proc.kill(); proc.wait()
            return False
        cancel_event.wait(0.25)
    if proc.returncode != 0:
        stderr_file.seek(0); err = stderr_file.read()
        raise RuntimeError(f"ffmpeg {kind} failed (code {proc.returncode}): {err[-300:]}")
finally:
    stderr_file.close()
```

---

### 3.4 🔴 C4 — `factory.py::select()` routing defects

**Location:** `factory.py` lines ~15–33.

**C4.1 — The `"/videoplayback" not in lower_url` clause is unsound.** It only excludes one URL shape; googlevideo adaptive formats are hosted on `*.googlevideo.com` (not `youtube.com`), so `any(host == h or host.endswith(...))` is `False` → the YouTube branch is skipped entirely → falls through to `return None` → progressive engine downloads video-only stream with no audio.

**C4.2 — Ordering: `media_type == "HLS"` branch is reachable for YouTube HLS manifests.** `youtube_adapter.js` emits `sd.hlsManifestUrl` with `mediaType: "HLS"`; the factory matches `media_type == "HLS"` and selects `HLSBackend`. That path then hits C3.2/C3.6 (403) and C3.3 (deadlock).

**C4.3 — `urlparse(download.url.raw).hostname` can be `None`** for malformed URLs → `host.endswith(...)` raises `AttributeError`. Guard: `host = (urlparse(...).hostname or "").lower()`.

**C4.4 — No muxing backend.** `DownloadBackendFactory` has no path for `PROGRESSIVE + companion_audio_url`. A `MuxBackend` (ffmpeg `-i video -i audio -map 0:v -map 1:a -c copy out.mp4`) must be added and returned for that combination, and for googlevideo hosts with companion audio. Also the progressive engine (not shown) never consults `companion_audio_url`.

**C4.5 — `_YOUTUBE_HOSTS` redundancy (minor):** `"www.youtube.com"` and `"m.youtube.com"` are dead entries because `host.endswith(".youtube.com")` already covers them via `"youtube.com"`; harmless but confusing.

**Fix sketch:**
```python
_GOOGLEVIDEO_HOSTS = ("googlevideo.com",)
...
host = (urlparse(download.url.raw).hostname or "").lower()
if any(host == h or host.endswith(f".{h}") for h in cls._GOOGLEVIDEO_HOSTS):
    if download.companion_audio_url:
        return MuxBackend()
    return None  # or reject explicitly
if media_type == "PROGRESSIVE" and download.companion_audio_url:
    return MuxBackend()
```

---

### 3.5 🔴 C5 — `orchestrator.py`: backend path skips segmentation, progress, resume

**Location:** `orchestrator.py` backend branch ~lines 78–118.

- **C5.1** `total_size` is set only *after* completion: `if self.download.total_size <= 0: self.download.total_size = self.download.downloaded_bytes`. `ProgressAggregator` was constructed with the original entity; percent calculations during download are 0% or `NaN%`.
- **C5.2** No progress reporting from `YouTubeBackend`/`_run_ffmpeg` (see C1.5).
- **C5.3** No manifest, no `.part` tracking, no resume for the backend path — S30B resume logic applies only to progressive.
- **C5.4** `_progress_aggregator.force_emit()` called after `total_size` set — verify aggregator reads `download.total_size` lazily; if cached at construction, the final emit is also wrong.
- **C5.5** `DownloadValidator.validate` called on both paths but with inconsistent contracts (backend path validates `final_path`; progressive path validates after assemble plus an implicit `.exists()`).
- **C5.6** `except Exception` swallows traceback (see C2).

**Fix:** on backend completion, set `downloaded_bytes` and `total_size` *before* `force_emit()`; have backends call `progress_reporter.report_progress(id, downloaded, total)` from their progress hooks; add `logger.exception`.

---

### 3.6 🟠 C6 — `service_worker.js::sendToDesktop`: dropped metadata

**Location:** `service_worker.js` ~lines 220–260.

- `headers: {}` — always empty, yet the backend path reads `download.custom_headers`. `payload.headers` from the content script is discarded.
- `size_bytes: Number.isFinite(payload.size_bytes) ? payload.size_bytes : null` — if the content script sends a string (`"12345"`), `Number.isFinite` is `false` → `null`. Coerce: `const n = Number(payload.size_bytes); Number.isFinite(n) ? n : null`. Same coercion bug for `width`, `height`, `bitrate`.
- `companion_audio_url: isHttpUrl(payload.companion_audio_url) ? ... : null` — correct here, but the adapter emits camelCase `companionAudioUrl` on the `MediaOption`; verify the mapping content-script → desktop client renames it. If not, companion audio is lost for every YouTube DASH download and the mux backend never triggers.
- `page_url: typeof payload.page_url === "string" ? payload.page_url : ""` — `overlay_manager.js::_send` passes `this._pageUrl()` as a separate argument to `desktop.sendDownload(option, pageUrl, reportStage)`; check the DesktopClient renames `pageUrl` → `payload.page_url`.

---

### 3.7 🟠 C7 — `youtube_adapter.js`: companion-audio pairing is unsound

**Location:** `youtube_adapter.js` ~lines 118–126.

```js
const fam = containerFamily(c.mimeType);
const match = audio.find((a) => containerFamily(a.mimeType) === fam) || audio[0];
if (match) c.companionAudioUrl = match.url;
```

- WebM video (VP9/AV1) + Opus audio is legal; WebM video + AAC audio is **not**. MP4 video (H.264) requires AAC/M4A audio. The `|| audio[0]` fallback pairs whatever audio comes first, often M4A with a WebM video → ffmpeg `-c copy` fails ("Could not find tag for codec vp9 in stream #0" or broken output).
- Container families: `video/webm; codecs="vp9"` → `"webm"`; `video/mp4; codecs="avc1..."` → `"mp4"`. Audio `audio/webm; codecs="opus"` → `"webm"`; `audio/mp4; codecs="mp4a.40.2"` → `"mp4"`. These match, but the `|| audio[0]` defeats the guard.

**Fix:**
```js
const FAMILY_AUDIO = { mp4: ["mp4", "m4a"], webm: ["webm", "weba"] };
const fam = containerFamily(c.mimeType);
const match = audio.find(a => FAMILY_AUDIO[fam]?.includes(containerFamily(a.mimeType))) || null;
c.companionAudioUrl = match ? match.url : null;
```
If no compatible audio exists, either drop the candidate or mark it `resourceType: "video"` and let the backend transcode — never silently pair wrong audio.

---

### 3.8 🟠 C8 — `overlay.js`: global request-sequence guard discards concurrent results

**Location:** `overlay.js::dispatchOption` (~lines 480–540).

```js
const reqSeq = ++this._requestSeq;
this._inFlight.add(option.id);
...
const result = await Promise.race([sendPromise, timeoutPromise]);
if (this.isDestroyed || reqSeq !== this._requestSeq) return;
```

If two options are dispatched in quick succession (user clicks format A then format B), `_requestSeq` advances; the *first* result is discarded at `reqSeq !== this._requestSeq`, yet `finally` still removes it from `_inFlight` and clears its pending row. The first request may have succeeded on the desktop but the UI only reflects the second; if the first failed, `setState(FAILED)` is never called for it.

**Fix:** use per-option sequence numbers: `this._optionSeq = new Map(); const seq = (this._optionSeq.get(option.id) || 0) + 1; this._optionSeq.set(option.id, seq);` and compare `seq !== this._optionSeq.get(option.id)` after await.

---

### 3.9 🟠 C9 — `overlay_manager.js`: `page_url` contract not verified

**Location:** `overlay_manager.js::_send` (~line 96).

```js
return this.desktop.sendDownload(option, this._pageUrl(), reportStage);
```

`_pageUrl()` returns `win.location.href` for top frames and `frame.tabUrl` for iframes. `service_worker.js` reads `payload.page_url`. Verify `DesktopClient.sendDownload` sets `payload.page_url = pageUrl`; if it forwards `option` as-is, `option.page_url` is `undefined` and the YouTube page URL is lost — yt-dlp cannot resolve `/videoplayback` URLs that require the referring page for signature extraction.

---

### 3.10 🟠 C10 — `youtube_adapter.js`: early return on stale `playerResponse` drops the page fallback

**Location:** `youtube_adapter.js::extract` (~lines 70–78).

```js
if (!response || !response.videoDetails || response.videoDetails.videoId !== videoId) return [];
```

If the MAIN-world bridge times out (2000 ms — short on cold player) **and** YouTube's SPA has removed the inline `ytInitialPlayerResponse` script (it does after navigation), `extract` returns `[]`. The `youtube-page` fallback is only emitted later (`if (out.length === 0 && !drmWide)`) — never reached on early return. Result: zero options, overlay stuck on "Waiting for media…".

**Fix:** move the page fallback before the early return:
```js
if (!response || response.videoDetails?.videoId !== videoId) {
  return [{
    playerId: "*", url: loc.href, mediaType: "YOUTUBE",
    resourceType: "combined", container: "mp4",
    qualityHint: "Best Available", title: null, isLive: false,
    isDrm: false, verified: true,
    variant: { kind: "youtube-page", video_id: videoId },
  }];
}
```

---

### 3.11 🟠 C11 — `sniffer.js`: regexes exclude YouTube manifests and progressive `videoplayback`

**Location:** `sniffer.js` lines ~12–17.

- `CHUNK_PATTERNS` includes `\/videoplayback\?.*[?&]sq=\d+`. YouTube progressive `itag=18` URLs usually carry `sq=0` → dropped.
- `MANIFEST_PATH_RE = /\/manifest\/(hls|dash)(\/|\?|$)/i` requires `hls` immediately followed by `/`, `?`, or end; YouTube's `manifest.googlevideo.com/api/manifest/hls_variant/...` has `hls_variant` → fails. `MANIFEST_URL_RE` requires `.m3u8` at end; YouTube's `hls_variant` URL carries query params but the regex allows `(\?.*)?$` — so only manifests whose path literally ends `.m3u8` are caught.

**Fix:**
```js
const MANIFEST_PATH_RE = /\/manifest\/(hls|dash)[-_a-z0-9]*(\/|\?|$)/i;
```
Remove `\/videoplayback\?.*[?&]sq=\d+` from `CHUNK_PATTERNS` (or restrict to `sq=\d+` when `itag` is absent) — the YouTube adapter should be the source of truth for YouTube.

---

### 3.12 🟡 C12 — `orchestrator.py`: S35A manifest-integrity check can corrupt resume

**Location:** `orchestrator.py` ~lines 150–165.

- The `else` branch deletes the temp file but leaves `seg.temp_file_path` pointing at a nonexistent path; downstream `SegmentWorker` may open it append-mode and create a zero-byte file, or `FileAssembler` fails. Set `seg.temp_file_path = None` or recreate.
- Truncating an open file (on Windows, if another handle exists) raises `PermissionError`; runs before workers spawn, so probably safe, but no guard against a stale worker from a previous run.
- **More important:** `SegmentRecord.downloaded_bytes` is only persisted when `save_all(segments)` is called *after* `execute_workers` returns. If the process dies mid-download, the manifest's `downloaded_bytes` is stale and this branch truncates valid data. Persist + `fsync` the manifest after each segment completion, not after the whole pool returns.

---

### 3.13 🟡 C13 — `youtube_adapter.js`: bridge timeout (2000 ms) too short on cold player init

**Location:** `youtube_adapter.js::extract` (~line 64).

```js
const data = await actx.bridge.request("youtube", { videoId }, 2000);
```

A cold `movie_player` can take >2 s to expose `getPlayerResponse()`. Combined with C10 this yields zero options on slow pages. Increase to 5000–8000 ms, or retry once after `yt-player-updated`.

---

### 3.14 🟡 C14 — `vimeo_adapter.js`: stale-config guard bypassed on channel/group URLs

**Location:** `vimeo_adapter.js::extract` (~line 62).

```js
const clipId = /^\/(?:video\/)?(\d+)/.exec(loc.pathname)?.[1];
if (clipId && config.video && String(config.video.id) !== clipId) return [];
```

For `vimeo.com/channels/staffpicks/123456`, `loc.pathname` is `/channels/staffpicks/123456`; the regex `^\/(?:video\/)?(\d+)` fails → `clipId` is `null` → the `if (clipId && ...)` guard is skipped → any config accepted, including from a different video. S10A's protection does not apply to channel/group/showcase URLs.

**Fix:** extract the numeric ID from the last path segment for all accepted URL shapes, and apply the stale check whenever an ID is found.

---

### 3.15 🟡 C15 — `service_worker.js`: reconnect logic can double-send

**Location:** `service_worker.js::sendViaNative` (~lines 160–175).

```js
if (hadCachedPort && allowReconnect && !PERMANENT_HOST_ERRORS.has(classified.errorCode)) {
  sendViaNative(message, { onStage, allowReconnect: false }).then(resolve);
  return;
}
```

If `port.postMessage` throws *after* the message was queued (Chrome native-messaging race), the reconnect re-sends the same `request_id`. The host may process it twice → duplicate download enqueued. Native messaging does not guarantee idempotency by `request_id` unless the host dedupes. Ensure the host dedupes on `request_id`, or do not reconnect on `postMessage` throw.

---

### 3.16 🟡 C16 — `base.py`: interface too thin to express cancellation/progress

**Location:** `base.py`.

- `progress_reporter` is optional and **ignored by both backends** — make it mandatory for long-running backends, or have the orchestrator wrap the backend's progress hook.
- `bool` return conflates "completed" with "cancelled" — a backend returning `False` for a recoverable error vs. user cancel are indistinguishable. Use an enum: `COMPLETED | CANCELLED | FAILED`.
- No way for the backend to report `total_size` before completion, so `ProgressAggregator` cannot compute percentages.

---

### 3.17 🟡 C17 — `orchestrator.py`: pause semantics and lifecycle

- `run()` returns `False` for pause, which the caller likely treats as failure. Pause should return a distinct state or raise `DownloadPaused`.
- `self.pause_event.clear()` is never called — if the orchestrator instance is reused for resume, it immediately re-pauses.
- `request_pause()` sets `PAUSING`; `run()` sets `PAUSED`; no transition back from `PAUSING` if workers finish before pause takes effect.

---

## 4. Cross-cutting Observations

1. **Contract drift between JS and Python.** `mediaType` casing/values, `companionAudioUrl` vs `companion_audio_url`, `pageUrl` vs `page_url`, `size_bytes` string-vs-number — none are validated at the boundary. Add a schema check at `sendToDesktop` and in `DownloadBackendFactory.select`.
2. **Error classification is starved.** `ErrorClassifier.classify(ex)` receives generic `RuntimeError`s with short messages; it cannot distinguish ffmpeg deadlock (cancel), 403 (permanent), yt-dlp `DownloadError` (retryable), or `OutTemplateError` (bug). Backends should raise typed exceptions.
3. **No end-to-end integration test for the YouTube path.** C1 alone would have been caught by a single test asserting `option.mediaType` is set for every adapter output. C3.3 (deadlock) would be caught by a 5 s smoke test on any real HLS stream.
4. **Progress reporting is effectively absent on both backend paths.** `ProgressReporter` is plumbed through `execute()` signatures but never invoked by any backend.

---

## 5. Recommended Fix Order

| Priority | Defect | Fix | Unblocks |
|---|---|---|---|
| 1 | C1 | Add `mediaType: "PROGRESSIVE"` to `youtube_adapter.js::toCandidate` and `vimeo_adapter.js` progressive loop | Chain A |
| 2 | C1.1–C1.4 | Rewrite `YouTubeBackend.execute` with template `outtmpl`, ffmpeg check, post-move, existence verification | Chain C |
| 3 | C3 | Rewrite `_run_ffmpeg`: drain stderr (temp file), add `-map`, `-protocol_whitelist`, `-nostdin`, `-loglevel`, headers, kill-on-cancel timeout | Chains B, D |
| 4 | C4 | Add `MuxBackend`; route `PROGRESSIVE + companion_audio_url` and googlevideo hosts; null-guard host | Chain D |
| 5 | C7 | Container-compatible companion-audio pairing in `youtube_adapter.js` | Chain D (mux success) |
| 6 | C11 | Fix `MANIFEST_PATH_RE`; remove broad `videoplayback` filter | Chain E |
| 7 | C10, C13 | Emit page fallback before early return; raise bridge timeout | "Waiting for media…" |
| 8 | C2, C5.6 | `logger.exception` in orchestrator; typed validator errors | Diagnosability |
| 9 |