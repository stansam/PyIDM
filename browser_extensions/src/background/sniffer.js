/**
 * PyIDM Media Stream & File Sniffer (background).
 *
 * Records media observations PER FRAME (tabId → frameId → observations) so each content-script
 * frame only ever sees requests its own document made. Observations are raw network facts; all
 * association, parsing and normalisation happen in the content-side DiscoveryCoordinator.
 *
 * Observation: { url, kind:"manifest"|"media", mediaType:"HLS"|"DASH"|"PROGRESSIVE",
 *                mimeType, sizeBytes, frameId, requestType, observedAt }
 */

const MANIFEST_URL_RE = /\.(m3u8|mpd)(\?.*)?$/i;
const MANIFEST_PATH_RE = /\/manifest\/(hls|dash)(\/|\?|$)/i;
const STANDALONE_MEDIA_URL_RE = /\.(mp4|webm|mkv|mov|m4v|mp3|m4a|aac|ogg|oga|opus|flac|wav)(\?.*)?$/i;

// Transient stream fragments, byte-range chunk URLs and segment templates are never downloads.
const CHUNK_PATTERNS = /(\.(ts|m4s|m4f|mp4frag|cmfv|cmfa)(\?|$)|[?&](range|bytestart)=\d+|\/frag\(\d+\)|\/fragments?[-_/]\d+|\/segment[-_]\d+|\/seg[-_]\d+|\/chunk[-_]\d+|\/sq\/\d+|init\.(mp4|m4s)|_TPL_\.mp4|\/template\/|\$Number\$|\$Time\$|\/videoplayback\?.*[?&]sq=\d+)/i;

const MANIFEST_MIMES = ["application/x-mpegurl", "application/vnd.apple.mpegurl", "audio/mpegurl", "audio/x-mpegurl", "application/dash+xml"];
const MIN_VIDEO_BYTES = 1000000;
const MIN_AUDIO_BYTES = 200000;
const MAX_PER_FRAME = 40;
const SESSION_STORAGE_KEY = "pyidm:frameMediaMap";
const OBSERVATION_TTL_MS = 30 * 60 * 1000;

// tabId -> Map<frameId, Array<Observation>>
const frameMediaMap = new Map();
let _persistTimer = null;

function _hasSessionStorage() {
  return typeof chrome !== "undefined" && chrome.storage && chrome.storage.session;
}

function _schedulePersistSession() {
  if (!_hasSessionStorage()) return;
  if (_persistTimer) return;
  _persistTimer = setTimeout(() => {
    _persistTimer = null;
    try {
      const serialized = {};
      const cutoff = Date.now() - OBSERVATION_TTL_MS;
      for (const [tabId, frames] of frameMediaMap.entries()) {
        const tabObj = {};
        for (const [frameId, list] of frames.entries()) {
          const valid = list.filter((o) => !o.observedAt || o.observedAt >= cutoff);
          if (valid.length) tabObj[String(frameId)] = valid;
        }
        if (Object.keys(tabObj).length) serialized[String(tabId)] = tabObj;
      }
      chrome.storage.session.set({ [SESSION_STORAGE_KEY]: serialized }).catch(() => {});
    } catch (_err) {}
  }, 250);
}

async function restoreSession() {
  if (!_hasSessionStorage()) return;
  try {
    const data = await chrome.storage.session.get(SESSION_STORAGE_KEY);
    const serialized = data && data[SESSION_STORAGE_KEY];
    if (!serialized || typeof serialized !== "object") return;
    const cutoff = Date.now() - OBSERVATION_TTL_MS;
    for (const [tabKey, tabObj] of Object.entries(serialized)) {
      const tabId = Number(tabKey);
      if (!Number.isInteger(tabId) || !tabObj || typeof tabObj !== "object") continue;
      for (const [frameKey, list] of Object.entries(tabObj)) {
        const frameId = Number(frameKey);
        if (!Number.isInteger(frameId) || !Array.isArray(list)) continue;
        for (const obs of list) {
          if (obs && obs.url && (!obs.observedAt || obs.observedAt >= cutoff)) {
            recordObservation(tabId, frameId, obs, { skipPersist: true });
          }
        }
      }
    }
  } catch (_err) {}
}

function formatBytes(bytes) {
  if (!bytes || bytes <= 0) return "";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let val = bytes;
  let unitIndex = 0;
  while (val >= 1024 && unitIndex < units.length - 1) {
    val /= 1024;
    unitIndex++;
  }
  const decimals = val < 10 && unitIndex > 0 ? 2 : 1;
  return `${val.toFixed(decimals)} ${units[unitIndex]}`;
}

function getFrameMedia(tabId, frameId) {
  const frames = frameMediaMap.get(tabId);
  const list = (frames && frames.get(frameId)) || [];
  const cutoff = Date.now() - OBSERVATION_TTL_MS;
  return list.filter((o) => !o.observedAt || o.observedAt >= cutoff);
}

function clearTabMedia(tabId) {
  if (frameMediaMap.delete(tabId)) _schedulePersistSession();
}

function clearFrameMedia(tabId, frameId) {
  const frames = frameMediaMap.get(tabId);
  if (frames && frames.delete(frameId)) _schedulePersistSession();
}

/** @returns {{observation:Object, isNew:boolean}|null} */
function recordObservation(tabId, frameId, observation, { skipPersist = false } = {}) {
  if (!frameMediaMap.has(tabId)) frameMediaMap.set(tabId, new Map());
  const frames = frameMediaMap.get(tabId);
  if (!frames.has(frameId)) frames.set(frameId, []);
  const list = frames.get(frameId);

  const existing = list.find((o) => o.url === observation.url);
  if (existing) {
    let changed = false;
    if (observation.sizeBytes && (!existing.sizeBytes || observation.sizeBytes > existing.sizeBytes)) {
      existing.sizeBytes = observation.sizeBytes;
      changed = true;
    }
    if (!existing.mimeType && observation.mimeType) {
      existing.mimeType = observation.mimeType;
      changed = true;
    }
    if (existing.kind !== "manifest" && observation.kind === "manifest") {
      existing.kind = "manifest";
      existing.mediaType = observation.mediaType;
      changed = true;
    }
    if (changed && !skipPersist) _schedulePersistSession();
    return changed ? { observation: existing, isNew: false } : null;
  }
  if (list.length >= MAX_PER_FRAME) list.shift();
  list.push(observation);
  if (!skipPersist) _schedulePersistSession();
  return { observation, isNew: true };
}

function headerValue(headers, name) {
  for (const h of headers || []) {
    if (h.name && h.name.toLowerCase() === name) return h.value || "";
  }
  return "";
}

/** Full resource size: Content-Range total for partial responses, else Content-Length. */
function resourceSize(details) {
  const range = headerValue(details.responseHeaders, "content-range");
  const m = /\/(\d+)\s*$/.exec(range);
  if (m) return parseInt(m[1], 10) || 0;
  if (details.statusCode === 206) return 0; // partial without a total: size unknown
  return parseInt(headerValue(details.responseHeaders, "content-length") || "0", 10) || 0;
}

/**
 * @param {(tabId:number, frameId:number, observation:Object, isNew:boolean) => void} onObservation
 */
function initStreamSniffer(onObservation) {
  if (!chrome.webRequest) return;

  const emit = (tabId, frameId, observation) => {
    const r = recordObservation(tabId, frameId, observation);
    if (r && onObservation) onObservation(tabId, frameId, r.observation, r.isNew);
  };

  chrome.webRequest.onBeforeRequest.addListener(
    (details) => {
      if (details.tabId < 0) return;
      // A (sub)frame navigating to a new document: its previous observations are history.
      if (details.type === "main_frame") {
        clearTabMedia(details.tabId);
        // S17: Notify content script to clear frame media store
        onObservation(details.tabId, 0, { action: "FRAME_MEDIA_CLEARED" }, true);
        return;
      }
      if (details.type === "sub_frame") {
        clearFrameMedia(details.tabId, details.frameId);
        // S17: Notify content script to clear frame media store
        onObservation(details.tabId, details.frameId, { action: "FRAME_MEDIA_CLEARED" }, true);
        return;
      }
      const url = details.url;
      if (CHUNK_PATTERNS.test(url)) return;
      if (MANIFEST_URL_RE.test(url) || MANIFEST_PATH_RE.test(url)) {
        const isHls = /\.m3u8(\?|$)/i.test(url) || /\/manifest\/hls/i.test(url);
        emit(details.tabId, details.frameId, {
          url,
          kind: "manifest",
          mediaType: isHls ? "HLS" : "DASH",
          mimeType: "",
          sizeBytes: 0,
          frameId: details.frameId,
          requestType: details.type,
          observedAt: Date.now(),
        });
      }
    },
    { urls: ["<all_urls>"] }
  );

  chrome.webRequest.onHeadersReceived.addListener(
    (details) => {
      if (details.tabId < 0 || !details.responseHeaders) return;
      if (details.statusCode && details.statusCode >= 400) return;
      const url = details.url;
      if (CHUNK_PATTERNS.test(url)) return;

      const contentType = headerValue(details.responseHeaders, "content-type").toLowerCase();
      const mime = contentType.split(";")[0].trim();

      if (MANIFEST_MIMES.includes(mime)) {
        // S16: Manifest observations are not verified (no media headers confirmed)
        emit(details.tabId, details.frameId, {
          url,
          kind: "manifest",
          mediaType: mime === "application/dash+xml" ? "DASH" : "HLS",
          mimeType: mime,
          sizeBytes: 0,
          frameId: details.frameId,
          requestType: details.type,
          observedAt: Date.now(),
          verified: false,
        });
        return;
      }

      const isVideo = mime.startsWith("video/") && mime !== "video/mp2t" && mime !== "video/iso.segment";
      const isAudio = mime.startsWith("audio/") && !mime.includes("mpegurl");
      const byExtension = !mime || mime === "application/octet-stream" || mime === "binary/octet-stream";
      const extMatch = byExtension && STANDALONE_MEDIA_URL_RE.test(url);
      if (!isVideo && !isAudio && !extMatch) return;

      const size = resourceSize(details);
      const audioLike = isAudio || (extMatch && /\.(mp3|m4a|aac|ogg|oga|opus|flac|wav)(\?|$)/i.test(url));
      const minBytes = audioLike ? MIN_AUDIO_BYTES : MIN_VIDEO_BYTES;
      // Unknown size is acceptable only for genuine <video>/<audio> element loads.
      if (size ? size < minBytes : details.type !== "media") return;

      // S16: Verified only when media response headers confirm valid media characteristics
      emit(details.tabId, details.frameId, {
        url,
        kind: "media",
        mediaType: "PROGRESSIVE",
        mimeType: isVideo || isAudio ? mime : "",
        sizeBytes: size || 0,
        sizeStr: formatBytes(size),
        frameId: details.frameId,
        requestType: details.type,
        observedAt: Date.now(),
        verified: true,
      });
    },
    { urls: ["<all_urls>"] },
    ["responseHeaders"]
  );

  chrome.tabs.onRemoved.addListener((tabId) => clearTabMedia(tabId));
  restoreSession();
}
