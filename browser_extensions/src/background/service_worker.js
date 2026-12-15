/**
 * PyIDM Extension Background Service Worker.
 *
 * Responsibilities (boundary only — discovery logic lives in the content scripts):
 *  - Frame-scoped delivery of sniffer observations (QUERY_FRAME_MEDIA / MEDIA_OBSERVED with {frameId}).
 *  - Frame identity (FRAME_HELLO) and child -> parent candidate relay (RELAY_TO_PARENT -> FRAME_RELAY).
 *  - Manifest text fetching for the content-side ManifestExtractor (FETCH_MANIFEST).
 *  - Desktop delivery over Native Messaging (com.pyidm.native.host) with structured error reporting.
 *
 * Bundled after sniffer.js by build.py (initStreamSniffer / getFrameMedia come from there).
 */

const NATIVE_HOST_NAME = "com.pyidm.native.host";
const NATIVE_TIMEOUT_MS = 65000;
const MANIFEST_FETCH_TIMEOUT_MS = 10000;
const MAX_MANIFEST_BYTES = 5 * 1024 * 1024;
const MAX_RELAY_CANDIDATES = 40;

const ERROR_CODES = Object.freeze({
  HOST_NOT_REGISTERED: "HOST_NOT_REGISTERED",
  HOST_FORBIDDEN: "HOST_FORBIDDEN",
  HOST_LAUNCH_FAILED: "HOST_LAUNCH_FAILED",
  CONNECTION_LOST: "CONNECTION_LOST",
  INVALID_RESPONSE: "INVALID_RESPONSE",
  PYIDM_UNAVAILABLE: "PYIDM_UNAVAILABLE",
  REQUEST_REJECTED: "REQUEST_REJECTED",
  REQUEST_CANCELLED: "REQUEST_CANCELLED",
});

const PERMANENT_HOST_ERRORS = new Set([
  ERROR_CODES.HOST_NOT_REGISTERED,
  ERROR_CODES.HOST_FORBIDDEN,
  ERROR_CODES.HOST_LAUNCH_FAILED,
]);

// Native messaging port state
let nativePort = null;
const pendingRequests = new Map(); // request_id -> { resolve, timer }
let requestCounter = 0;

// ------------------------------------------------------------------ error classification

function classifyNativeDisconnectError(rawMessage) {
  const raw = typeof rawMessage === "string" ? rawMessage.trim() : "";
  if (/not found|not registered|invalid native messaging/i.test(raw)) {
    return {
      errorCode: ERROR_CODES.HOST_NOT_REGISTERED,
      reason: "PyIDM native messaging host is not registered or its manifest is invalid.",
    };
  }
  if (/forbidden|access.*denied|not allowed/i.test(raw)) {
    return {
      errorCode: ERROR_CODES.HOST_FORBIDDEN,
      reason: "This browser extension ID is not authorized in the PyIDM native host manifest.",
    };
  }
  if (/exited|failed to start|cannot find the file|launcher|not a valid win32/i.test(raw)) {
    return {
      errorCode: ERROR_CODES.HOST_LAUNCH_FAILED,
      reason: "PyIDM native host launcher failed to start.",
    };
  }
  return {
    errorCode: ERROR_CODES.CONNECTION_LOST,
    reason: raw ? `Connection to PyIDM native host lost: ${raw}` : "Connection to PyIDM native host lost.",
  };
}

// ------------------------------------------------------------------ native messaging

function failAllPending(errorCode, reason, rawDetail = "") {
  for (const [id, entry] of pendingRequests) {
    clearTimeout(entry.timer);
    pendingRequests.delete(id);
    entry.resolve({
      type: "DOWNLOAD_REJECTED",
      request_id: id,
      error_code: errorCode,
      reason,
      detail: rawDetail,
    });
  }
}

function connectNativePort() {
  if (nativePort) return { port: nativePort, error: null };
  if (typeof chrome === "undefined" || !chrome.runtime || typeof chrome.runtime.connectNative !== "function") {
    return {
      port: null,
      error: {
        errorCode: ERROR_CODES.PYIDM_UNAVAILABLE,
        reason: "Native messaging API is unavailable in this browser context.",
      },
    };
  }

  try {
    const port = chrome.runtime.connectNative(NATIVE_HOST_NAME);
    if (!port) {
      return {
        port: null,
        error: {
          errorCode: ERROR_CODES.PYIDM_UNAVAILABLE,
          reason: "Failed to open native messaging port.",
        },
      };
    }
    nativePort = port;
    port.onMessage.addListener(handleNativeMessage);
    port.onDisconnect.addListener(() => {
      const lastErr = chrome.runtime && chrome.runtime.lastError;
      const rawMsg = lastErr && lastErr.message ? String(lastErr.message) : "";
      if (nativePort === port) nativePort = null;
      const classified = classifyNativeDisconnectError(rawMsg);
      failAllPending(classified.errorCode, classified.reason, rawMsg);
    });
    return { port, error: null };
  } catch (err) {
    nativePort = null;
    const rawMsg = err && err.message ? String(err.message) : "";
    const classified = classifyNativeDisconnectError(rawMsg);
    return {
      port: null,
      error: {
        errorCode: classified.errorCode,
        reason: classified.reason,
      },
    };
  }
}

function handleNativeMessage(response) {
  if (!response || typeof response !== "object") return;
  const reqId = response.request_id;
  const entry = reqId && pendingRequests.get(reqId);
  if (!entry) return;

  pendingRequests.delete(reqId);
  clearTimeout(entry.timer);

  const msgType = typeof response.type === "string" ? response.type : "";
  if (msgType === "DOWNLOAD_ACCEPTED" || msgType === "STATUS_RESPONSE") {
    entry.resolve(response);
    return;
  }
  if (msgType === "DOWNLOAD_REJECTED") {
    entry.resolve({
      type: "DOWNLOAD_REJECTED",
      request_id: reqId,
      error_code: typeof response.error_code === "string" ? response.error_code : ERROR_CODES.REQUEST_REJECTED,
      reason: typeof response.reason === "string" && response.reason ? response.reason : "PyIDM rejected the download request.",
    });
    return;
  }
  if (msgType === "ERROR") {
    entry.resolve({
      type: "DOWNLOAD_REJECTED",
      request_id: reqId,
      error_code: typeof response.error_code === "string" ? response.error_code : ERROR_CODES.INVALID_RESPONSE,
      reason: typeof response.error === "string" && response.error ? response.error : "PyIDM native host returned an error.",
    });
    return;
  }

  entry.resolve({
    type: "DOWNLOAD_REJECTED",
    request_id: reqId,
    error_code: ERROR_CODES.INVALID_RESPONSE,
    reason: "Received an invalid response from PyIDM native host.",
  });
}

function sendViaNative(message, { onStage, allowReconnect = true } = {}) {
  return new Promise((resolve) => {
    const hadCachedPort = Boolean(nativePort);
    const { port, error } = connectNativePort();
    if (!port) {
      resolve({
        type: "DOWNLOAD_REJECTED",
        request_id: message.request_id,
        error_code: (error && error.errorCode) || ERROR_CODES.PYIDM_UNAVAILABLE,
        reason: (error && error.reason) || "PyIDM native host is unavailable.",
      });
      return;
    }

    const timer = setTimeout(() => {
      pendingRequests.delete(message.request_id);
      resolve({
        type: "DOWNLOAD_REJECTED",
        request_id: message.request_id,
        error_code: ERROR_CODES.PYIDM_UNAVAILABLE,
        reason: "PyIDM desktop app did not respond (timed out).",
      });
    }, NATIVE_TIMEOUT_MS);

    pendingRequests.set(message.request_id, { resolve, timer });

    try {
      port.postMessage(message);
      if (typeof onStage === "function") onStage("sending");
    } catch (err) {
      clearTimeout(timer);
      pendingRequests.delete(message.request_id);
      if (nativePort === port) nativePort = null;

      const rawMsg = err && err.message ? String(err.message) : "";
      const classified = classifyNativeDisconnectError(rawMsg);

      // Reconnect once only if an existing idle port broke right as we posted to it.
      if (hadCachedPort && allowReconnect && !PERMANENT_HOST_ERRORS.has(classified.errorCode)) {
        sendViaNative(message, { onStage, allowReconnect: false }).then(resolve);
        return;
      }

      resolve({
        type: "DOWNLOAD_REJECTED",
        request_id: message.request_id,
        error_code: classified.errorCode,
        reason: classified.reason,
        detail: rawMsg,
      });
    }
  });
}

// ------------------------------------------------------------------ desktop delivery

function isHttpUrl(value) {
  if (typeof value !== "string") return false;
  try {
    const u = new URL(value);
    return u.protocol === "http:" || u.protocol === "https:";
  } catch (_err) {
    return false;
  }
}

function cleanFilename(name) {
  if (typeof name !== "string") return null;
  const cleaned = name.replace(/[\\/*?:"<>|\x00-\x1f\x7f]/g, " ").replace(/\s+/g, " ").trim().slice(0, 180);
  return cleaned || null;
}

/**
 * Deliver a download to the desktop app via Native Messaging.
 */
async function sendToDesktop(type, payload, options = {}) {
  if (!payload || !isHttpUrl(payload.url)) {
    return {
      type: "DOWNLOAD_REJECTED",
      error_code: ERROR_CODES.REQUEST_REJECTED,
      reason: "Invalid download URL.",
    };
  }

  const cookies = typeof payload.cookies === "string" ? payload.cookies : "";
  const referrer = typeof payload.referrer === "string" ? payload.referrer : "";

  const message = {
    type,
    request_id: `req_${++requestCounter}`,
    url: payload.url,
    filename: cleanFilename(payload.filename),
    title: typeof payload.title === "string" ? payload.title : "",
    container: typeof payload.container === "string" ? payload.container : null,
    quality: typeof payload.quality === "string" ? payload.quality : "",
    size_str: typeof payload.size_str === "string" ? payload.size_str : "",
    size_bytes: Number.isFinite(payload.size_bytes) ? payload.size_bytes : null,
    media_type: typeof payload.media_type === "string" ? payload.media_type : "PROGRESSIVE",
    resource_type: typeof payload.resource_type === "string" ? payload.resource_type : null,
    width: Number.isFinite(payload.width) ? payload.width : null,
    height: Number.isFinite(payload.height) ? payload.height : null,
    bitrate: Number.isFinite(payload.bitrate) ? payload.bitrate : null,
    codecs: typeof payload.codecs === "string" ? payload.codecs : null,
    is_live: Boolean(payload.is_live),
    companion_audio_url: isHttpUrl(payload.companion_audio_url) ? payload.companion_audio_url : null,
    variant: payload.variant && typeof payload.variant === "object" ? payload.variant : null,
    page_url: typeof payload.page_url === "string" ? payload.page_url : "",
    headers: {},
    cookies,
    referrer,
  };

  return sendViaNative(message, options);
}

// ------------------------------------------------------------------ frames

function getParentFrameId(tabId, frameId) {
  return new Promise((resolve) => {
    if (frameId === 0) {
      resolve(-1);
      return;
    }
    if (!chrome.webNavigation || typeof chrome.webNavigation.getFrame !== "function") {
      resolve(0);
      return;
    }
    try {
      chrome.webNavigation.getFrame({ tabId, frameId }, (details) => {
        const err = chrome.runtime.lastError;
        resolve(!err && details && Number.isInteger(details.parentFrameId) ? details.parentFrameId : 0);
      });
    } catch (_err) {
      resolve(0);
    }
  });
}

function sendToFrame(tabId, frameId, message) {
  try {
    const p = chrome.tabs.sendMessage(tabId, message, { frameId });
    if (p && typeof p.catch === "function") p.catch(() => {});
  } catch (_err) {
    // frame gone / no content script
  }
}

const RELAY_FIELDS = [
  "url", "mimeType", "width", "height", "bitrate", "resourceType", "discoveryMethod", "mediaType", "codecs",
  "container", "sizeBytes", "sizeIsEstimate", "frameRate", "durationSec", "isLive", "isDrm", "title",
  "qualityHint", "variantId", "parentKey", "supersedes", "companionAudioUrl", "variant", "verified", "observedAt", "frameId",
];

function sanitizeRelay(candidates) {
  const out = [];
  for (const c of Array.isArray(candidates) ? candidates.slice(0, MAX_RELAY_CANDIDATES) : []) {
    if (!c || !isHttpUrl(c.url)) continue;
    const clean = {};
    for (const f of RELAY_FIELDS) if (c[f] !== undefined) clean[f] = c[f];
    out.push(clean);
  }
  return out;
}

// ------------------------------------------------------------------ manifests

function looksLikeManifest(text) {
  if (typeof text !== "string") return false;
  return /^\uFEFF?#EXTM3U/.test(text.trimStart().slice(0, 64)) || /<MPD[\s>]/.test(text.slice(0, 4096));
}

async function fetchManifest(url, headers = {}) {
  if (!isHttpUrl(url)) return { ok: false, error: "invalid-url" };
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), MANIFEST_FETCH_TIMEOUT_MS);
  try {
    const res = await fetch(url, {
      credentials: "include",
      signal: controller.signal,
      cache: "no-store",
      headers,
    });
    if (!res.ok) return { ok: false, error: `HTTP ${res.status}` };
    const declared = parseInt(res.headers.get("content-length") || "0", 10);
    if (declared > MAX_MANIFEST_BYTES) return { ok: false, error: "too-large" };
    const text = await res.text();
    if (text.length > MAX_MANIFEST_BYTES) return { ok: false, error: "too-large" };
    if (!looksLikeManifest(text)) return { ok: false, error: "not-a-manifest" };
    return { ok: true, text, finalUrl: res.url || url };
  } catch (err) {
    return { ok: false, error: (err && err.name) === "AbortError" ? "timeout" : "network-error" };
  } finally {
    clearTimeout(timer);
  }
}

// ------------------------------------------------------------------ wiring

function initBackgroundListeners() {
  if (typeof initStreamSniffer === "function") {
    initStreamSniffer((tabId, frameId, observation) => {
      sendToFrame(tabId, frameId, { action: "MEDIA_OBSERVED", observation });
    });
  }

  if (typeof chrome === "undefined" || !chrome.runtime) return;

  if (chrome.tabs && chrome.tabs.onUpdated) {
    chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
      if (!changeInfo.title && !changeInfo.url) return;
      try {
        const p = chrome.tabs.sendMessage(tabId, {
          action: "TAB_CONTEXT_UPDATED",
          tabTitle: (tab && tab.title) || "",
          tabUrl: (tab && tab.url) || "",
        });
        if (p && typeof p.catch === "function") p.catch(() => {});
      } catch (_err) {
        // no receivers
      }
    });
  }

  if (chrome.runtime.onInstalled && chrome.contextMenus) {
    chrome.runtime.onInstalled.addListener(() => {
      chrome.contextMenus.create({
        id: "pyidm_download_link",
        title: "Download with PyIDM",
        contexts: ["link", "video", "audio"],
      });
    });
  }

  if (chrome.contextMenus && chrome.contextMenus.onClicked) {
    chrome.contextMenus.onClicked.addListener((info, tab) => {
      const targetUrl = info.linkUrl || info.srcUrl;
      if (info.menuItemId === "pyidm_download_link" && isHttpUrl(targetUrl)) {
        sendToDesktop("ENQUEUE_DOWNLOAD", { url: targetUrl, page_url: tab ? tab.url : "" }).then((resp) => {
          if (resp && resp.type !== "DOWNLOAD_ACCEPTED") {
            console.warn("[PyIDM] Context menu download failed:", resp.error_code, resp.reason);
          }
        });
      }
    });
  }

  if (chrome.runtime.onConnect) {
    chrome.runtime.onConnect.addListener((port) => {
      if (!port || port.name !== "pyidm-download") return;
      let disconnected = false;
      port.onDisconnect.addListener(() => {
        disconnected = true;
      });
      port.onMessage.addListener((message) => {
        if (!message || typeof message !== "object" || message.action !== "START_DOWNLOAD") return;
        const safePost = (msg) => {
          if (disconnected) return;
          try {
            port.postMessage(msg);
          } catch (_err) {
            disconnected = true;
          }
        };
        sendToDesktop("ENQUEUE_MEDIA_DOWNLOAD", message.payload, {
          onStage: (stage) => safePost({ type: "STAGE", stage }),
        }).then(
          (response) => safePost({ type: "RESULT", response }),
          (err) =>
            safePost({
              type: "RESULT",
              response: {
                type: "DOWNLOAD_REJECTED",
                error_code: ERROR_CODES.PYIDM_UNAVAILABLE,
                reason: (err && err.message) || "PyIDM background worker unavailable.",
              },
            })
        );
      });
    });
  }

  if (chrome.runtime.onMessage) {
    chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
      if (!message || typeof message !== "object") return false;
      const tabId = sender.tab ? sender.tab.id : -1;
      const frameId = Number.isInteger(sender.frameId) ? sender.frameId : 0;

      switch (message.action) {
        case "START_DOWNLOAD":
          sendToDesktop("ENQUEUE_MEDIA_DOWNLOAD", message.payload).then(sendResponse, () =>
            sendResponse({
              type: "DOWNLOAD_REJECTED",
              error_code: ERROR_CODES.PYIDM_UNAVAILABLE,
              reason: "PyIDM background worker unavailable.",
            })
          );
          return true;

        case "PING_NATIVE_HOST":
          sendViaNative({ type: "PING", request_id: `ping_${++requestCounter}` }).then(sendResponse);
          return true;

        case "QUERY_FRAME_MEDIA":
          sendResponse({
            frameId,
            observations: tabId >= 0 && typeof getFrameMedia === "function" ? getFrameMedia(tabId, frameId) : [],
          });
          return false;

        case "FRAME_HELLO":
          getParentFrameId(tabId, frameId).then((parentFrameId) =>
            sendResponse({
              frameId,
              parentFrameId,
              tabTitle: sender.tab && typeof sender.tab.title === "string" ? sender.tab.title : "",
              tabUrl: sender.tab && typeof sender.tab.url === "string" ? sender.tab.url : "",
            })
          );
          return true;

        case "FETCH_MANIFEST":
          fetchManifest(message.url, message.headers || {}).then(sendResponse);
          return true;

        case "RELAY_TO_PARENT":
          if (tabId < 0 || frameId === 0) {
            sendResponse({ ok: false });
            return false;
          }
          getParentFrameId(tabId, frameId).then((parentFrameId) => {
            if (parentFrameId >= 0) {
              sendToFrame(tabId, parentFrameId, {
                action: "FRAME_RELAY",
                fromFrameId: frameId,
                candidates: sanitizeRelay(message.candidates),
              });
            }
            sendResponse({ ok: parentFrameId >= 0 });
          });
          return true;

        default:
          return false;
      }
    });
  }
}

initBackgroundListeners();

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    NATIVE_HOST_NAME,
    NATIVE_TIMEOUT_MS,
    ERROR_CODES,
    classifyNativeDisconnectError,
    connectNativePort,
    handleNativeMessage,
    sendViaNative,
    sendToDesktop,
    initBackgroundListeners,
    _resetForTesting() {
      nativePort = null;
      requestCounter = 0;
      for (const entry of pendingRequests.values()) clearTimeout(entry.timer);
      pendingRequests.clear();
    },
  };
}
