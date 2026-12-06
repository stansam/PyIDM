/**
 * PyIDM Extension Background Service Worker.
 *
 * Responsibilities (boundary only — discovery logic lives in the content scripts):
 *  - Frame-scoped delivery of sniffer observations (QUERY_FRAME_MEDIA / MEDIA_OBSERVED with {frameId}).
 *  - Frame identity (FRAME_HELLO) and child → parent candidate relay (RELAY_TO_PARENT → FRAME_RELAY).
 *  - Manifest text fetching for the content-side ManifestExtractor (FETCH_MANIFEST).
 *  - Desktop delivery: local HTTP loopback API first, Native Messaging host as fallback.
 *
 * Bundled after sniffer.js by build.py (initStreamSniffer / getFrameMedia come from there).
 */

const NATIVE_HOST_NAME = "com.pyidm.native.host";
const FALLBACK_API_URL = "http://127.0.0.1:8743/api/v1/downloads";
const FALLBACK_API_KEY = "pyidm-local-dev-secret-key-256";

const HTTP_TIMEOUT_MS = 4000;
const NATIVE_TIMEOUT_MS = 6000;
const MANIFEST_FETCH_TIMEOUT_MS = 10000;
const MAX_MANIFEST_BYTES = 5 * 1024 * 1024;
const MAX_RELAY_CANDIDATES = 40;

let nativePort = null;
const pendingRequests = new Map(); // request_id -> { resolve, timer }
let requestCounter = 0;

// ------------------------------------------------------------------ native messaging

function failAllPending(reason) {
  for (const [id, entry] of pendingRequests) {
    clearTimeout(entry.timer);
    entry.resolve({ type: "DOWNLOAD_REJECTED", reason });
    pendingRequests.delete(id);
  }
}

function connectNativePort() {
  if (nativePort) return nativePort;
  try {
    nativePort = chrome.runtime.connectNative(NATIVE_HOST_NAME);
    nativePort.onMessage.addListener(handleNativeMessage);
    nativePort.onDisconnect.addListener(() => {
      // Reading lastError marks it handled; unanswered requests must not hang forever.
      const err = chrome.runtime.lastError;
      nativePort = null;
      failAllPending(err && err.message ? `Native host disconnected: ${err.message}` : "Native host disconnected");
    });
  } catch (_err) {
    nativePort = null;
  }
  return nativePort;
}

function handleNativeMessage(response) {
  const reqId = response && response.request_id;
  const entry = reqId && pendingRequests.get(reqId);
  if (!entry) return;
  pendingRequests.delete(reqId);
  clearTimeout(entry.timer);
  entry.resolve(response);
}

function sendViaNative(message) {
  return new Promise((resolve) => {
    const port = connectNativePort();
    if (!port) {
      resolve({ type: "DOWNLOAD_REJECTED", reason: "PyIDM desktop app is not running" });
      return;
    }
    const timer = setTimeout(() => {
      pendingRequests.delete(message.request_id);
      resolve({ type: "DOWNLOAD_REJECTED", reason: "PyIDM desktop app did not respond (timed out)" });
    }, NATIVE_TIMEOUT_MS);
    pendingRequests.set(message.request_id, { resolve, timer });
    try {
      port.postMessage(message);
    } catch (_err) {
      clearTimeout(timer);
      pendingRequests.delete(message.request_id);
      nativePort = null;
      resolve({ type: "DOWNLOAD_REJECTED", reason: "Native host disconnected" });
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

async function postToLoopback(body) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), HTTP_TIMEOUT_MS);
  try {
    const res = await fetch(FALLBACK_API_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-PyIDM-Key": FALLBACK_API_KEY },
      body: JSON.stringify(body),
      signal: controller.signal,
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    let data = {};
    try {
      data = await res.json();
    } catch (_err) {
      data = {};
    }
    return { type: "DOWNLOAD_ACCEPTED", ...(data && typeof data === "object" ? data : {}) };
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Deliver a download to the desktop app. The filename produced by the content-side normalizer
 * (title + container, independent of the menu label) is forwarded unchanged.
 */
async function sendToDesktop(type, payload) {
  if (!payload || !isHttpUrl(payload.url)) {
    return { type: "DOWNLOAD_REJECTED", reason: "Invalid download URL." };
  }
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
  };

  try {
    return await postToLoopback(message);
  } catch (_err) {
    // GUI loopback API offline → Native Messaging host.
    return sendViaNative(message);
  }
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
  return /^﻿?#EXTM3U/.test(text.trimStart().slice(0, 64)) || /<MPD[\s>]/.test(text.slice(0, 4096));
}

async function fetchManifest(url) {
  if (!isHttpUrl(url)) return { ok: false, error: "invalid-url" };
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), MANIFEST_FETCH_TIMEOUT_MS);
  try {
    const res = await fetch(url, { credentials: "include", signal: controller.signal, cache: "no-store" });
    if (!res.ok) return { ok: false, error: `HTTP ${res.status}` };
    const declared = parseInt(res.headers.get("content-length") || "0", 10);
    if (declared > MAX_MANIFEST_BYTES) return { ok: false, error: "too-large" };
    const text = await res.text();
    if (text.length > MAX_MANIFEST_BYTES) return { ok: false, error: "too-large" };
    // Only manifest text is ever handed back to the page context's content script.
    if (!looksLikeManifest(text)) return { ok: false, error: "not-a-manifest" };
    return { ok: true, text, finalUrl: res.url || url };
  } catch (err) {
    return { ok: false, error: (err && err.name) === "AbortError" ? "timeout" : "network-error" };
  } finally {
    clearTimeout(timer);
  }
}

// ------------------------------------------------------------------ wiring

initStreamSniffer((tabId, frameId, observation) => {
  sendToFrame(tabId, frameId, { action: "MEDIA_OBSERVED", observation });
});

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

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({
    id: "pyidm_download_link",
    title: "Download with PyIDM",
    contexts: ["link", "video", "audio"],
  });
});

chrome.contextMenus.onClicked.addListener((info, tab) => {
  const targetUrl = info.linkUrl || info.srcUrl;
  if (info.menuItemId === "pyidm_download_link" && isHttpUrl(targetUrl)) {
    sendToDesktop("ENQUEUE_DOWNLOAD", { url: targetUrl, page_url: tab ? tab.url : "" });
  }
});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || typeof message !== "object") return false;
  const tabId = sender.tab ? sender.tab.id : -1;
  const frameId = Number.isInteger(sender.frameId) ? sender.frameId : 0;

  switch (message.action) {
    case "START_DOWNLOAD":
      sendToDesktop("ENQUEUE_MEDIA_DOWNLOAD", message.payload).then(sendResponse, () =>
        sendResponse({ type: "DOWNLOAD_REJECTED", reason: "PyIDM background worker unavailable" })
      );
      return true;

    case "QUERY_FRAME_MEDIA":
      sendResponse({ frameId, observations: tabId >= 0 ? getFrameMedia(tabId, frameId) : [] });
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
      fetchManifest(message.url).then(sendResponse);
      return true;

    case "RELAY_TO_PARENT":
      if (tabId < 0 || frameId === 0) {
        sendResponse({ ok: false });
        return false;
      }
      getParentFrameId(tabId, frameId).then((parentFrameId) => {
        if (parentFrameId >= 0) {
          sendToFrame(tabId, parentFrameId, { action: "FRAME_RELAY", fromFrameId: frameId, candidates: sanitizeRelay(message.candidates) });
        }
        sendResponse({ ok: parentFrameId >= 0 });
      });
      return true;

    default:
      return false;
  }
});
