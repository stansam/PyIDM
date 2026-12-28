import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);

// Load modular content scripts in the exact dependency order used by build.py
const U = require("../../browser_extensions/src/content/core/utils.js");
const C = require("../../browser_extensions/src/content/core/contracts.js");
require("../../browser_extensions/src/content/core/media_utils.js");
require("../../browser_extensions/src/content/core/manifest_parser.js");
require("../../browser_extensions/src/content/core/title_resolver.js");
const N = require("../../browser_extensions/src/content/core/normalizer.js");
require("../../browser_extensions/src/content/core/player_registry.js");
const { ERROR_CODES, RuntimeChannel, DesktopClient } = require("../../browser_extensions/src/content/core/messaging.js");
require("../../browser_extensions/src/content/core/page_bridge_client.js");
require("../../browser_extensions/src/content/core/discovery_coordinator.js");
require("../../browser_extensions/src/content/extractors/dom_extractor.js");
require("../../browser_extensions/src/content/extractors/network_extractor.js");
require("../../browser_extensions/src/content/extractors/manifest_extractor.js");
require("../../browser_extensions/src/content/extractors/frame_extractor.js");
require("../../browser_extensions/src/content/extractors/player_config_extractor.js");
require("../../browser_extensions/src/content/extractors/site_extractor_registry.js");
const { PyIDMVideoOverlay, PILL_STATES, DISCOVERY } = require("../../browser_extensions/src/content/ui/overlay.js");
const { OverlayManager } = require("../../browser_extensions/src/content/ui/overlay_manager.js");
const { createPyIDM } = require("../../browser_extensions/src/content/bootstrap.js");

const serviceWorker = require("../../browser_extensions/src/background/service_worker.js");

// ---------------------------------------------------------------------------
// Minimal Faithful DOM / ShadowRoot / Event / Chrome Runtime Harness
// ---------------------------------------------------------------------------

class ClassList {
  constructor() {
    this._set = new Set();
  }
  add(...tokens) {
    for (const t of tokens) if (t) this._set.add(t);
  }
  remove(...tokens) {
    for (const t of tokens) this._set.delete(t);
  }
  toggle(token, force) {
    if (force === undefined) {
      if (this._set.has(token)) {
        this._set.delete(token);
        return false;
      }
      this._set.add(token);
      return true;
    }
    if (force) {
      this._set.add(token);
      return true;
    }
    this._set.delete(token);
    return false;
  }
  contains(token) {
    return this._set.has(token);
  }
}

class FakeNode {
  constructor(tagName, ownerDocument, nodeType = 1) {
    this.tagName = tagName ? tagName.toUpperCase() : "";
    this.nodeType = nodeType;
    this.ownerDocument = ownerDocument;
    this.parentNode = null;
    this.parentElement = null;
    this.childNodes = [];
    this.attributes = new Map();
    this.dataset = {};
    this.style = {};
    this.classList = new ClassList();
    this._listeners = new Map();
    this._textContent = "";
    this._rect = { left: 100, top: 100, right: 740, bottom: 460, width: 640, height: 360 };
    this._computedStyle = { display: "block", visibility: "visible", opacity: "1" };
    this.shadowRoot = null;
    this._closedShadow = null;
    this.host = null;
    this.disabled = false;
    this.tabIndex = 0;
  }

  set className(val) {
    this.classList = new ClassList();
    for (const part of String(val || "").split(/\s+/).filter(Boolean)) {
      this.classList.add(part);
    }
  }
  get className() {
    return Array.from(this.classList._set).join(" ");
  }

  get textContent() {
    if (this.childNodes.length === 0) return this._textContent;
    return this._textContent + this.childNodes.map((c) => c.textContent).join("");
  }
  set textContent(val) {
    this.childNodes = [];
    this._textContent = val == null ? "" : String(val);
  }

  get firstChild() {
    return this.childNodes[0] || null;
  }
  get isConnected() {
    let cur = this;
    while (cur.parentNode) cur = cur.parentNode;
    return cur === this.ownerDocument || cur === this.ownerDocument?.documentElement;
  }
  get offsetWidth() {
    return 170;
  }
  get offsetHeight() {
    return 30;
  }

  setAttribute(k, v) {
    this.attributes.set(k, String(v));
    if (k === "src") this.src = String(v);
    if (k === "title") this.title = String(v);
  }
  getAttribute(k) {
    return this.attributes.has(k) ? this.attributes.get(k) : null;
  }
  hasAttribute(k) {
    return this.attributes.has(k);
  }

  append(...nodes) {
    for (const n of nodes) this.appendChild(n);
  }

  appendChild(child) {
    if (child.nodeType === 11 && !child.host) {
      // DocumentFragment
      for (const c of [...child.childNodes]) this.appendChild(c);
      child.childNodes = [];
      return child;
    }
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    child.parentElement = this.nodeType === 1 ? this : null;
    this.childNodes.push(child);
    return child;
  }

  replaceChildren(...nodes) {
    for (const c of [...this.childNodes]) {
      c.parentNode = null;
      c.parentElement = null;
    }
    this.childNodes = [];
    this.append(...nodes);
  }

  remove() {
    if (this.parentNode) this.parentNode.removeChild(this);
  }

  removeChild(child) {
    const idx = this.childNodes.indexOf(child);
    if (idx >= 0) {
      this.childNodes.splice(idx, 1);
      child.parentNode = null;
      child.parentElement = null;
    }
    return child;
  }

  contains(node) {
    if (!node) return false;
    if (node === this) return true;
    for (const c of this.childNodes) {
      if (c.contains(node)) return true;
    }
    return false;
  }

  getRootNode() {
    let cur = this;
    while (cur.parentNode) cur = cur.parentNode;
    return cur;
  }

  attachShadow({ mode }) {
    const sh = new FakeNode("#shadow-root", this.ownerDocument, 11);
    sh.host = this;
    if (mode === "open") this.shadowRoot = sh;
    else this._closedShadow = sh;
    return sh;
  }

  getBoundingClientRect() {
    return { ...this._rect };
  }

  addEventListener(type, fn, opts = {}) {
    if (!this._listeners.has(type)) this._listeners.set(type, []);
    this._listeners.get(type).push(fn);
    if (opts && opts.signal) {
      opts.signal.addEventListener("abort", () => this.removeEventListener(type, fn));
    }
  }

  removeEventListener(type, fn) {
    const arr = this._listeners.get(type);
    if (!arr) return;
    const idx = arr.indexOf(fn);
    if (idx >= 0) arr.splice(idx, 1);
  }

  dispatchEvent(evt) {
    const event = typeof evt === "string" ? { type: evt } : evt;
    if (!event.target) event.target = this;
    if (!event.stopPropagation) event.stopPropagation = () => {};
    if (!event.preventDefault) event.preventDefault = () => {};
    const list = this._listeners.get(event.type) || [];
    for (const fn of [...list]) fn(event);
  }

  _matchesSelector(sel) {
    if (sel === "*") return true;
    const attrMatch = /^\.([a-z0-9_-]+)\[data-option-id\]$/i.exec(sel);
    if (attrMatch) return this.classList.contains(attrMatch[1]) && this.dataset.optionId !== undefined;
    if (sel.startsWith(".")) return this.classList.contains(sel.slice(1));
    if (sel === "source[src]") return this.tagName === "SOURCE" && Boolean(this.src || this.getAttribute("src"));
    return this.tagName === sel.toUpperCase();
  }

  querySelectorAll(selector) {
    const selectors = selector.split(",").map((s) => s.trim()).filter(Boolean);
    const results = [];
    const walk = (node) => {
      for (const c of node.childNodes) {
        if (c.nodeType === 1 && selectors.some((s) => c._matchesSelector(s))) results.push(c);
        walk(c);
      }
    };
    walk(this);
    return results;
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
}

function createFakeEnvironment({ inIframe = false, innerWidth = 1280, innerHeight = 800 } = {}) {
  const docListeners = new Map();
  const winListeners = new Map();
  const observerInstances = [];

  class FakeMutationObserver {
    constructor(cb) {
      this.cb = cb;
      this.disconnected = false;
      observerInstances.push(this);
    }
    observe() {}
    disconnect() {
      this.disconnected = true;
    }
    trigger(records) {
      if (!this.disconnected) this.cb(records);
    }
  }

  class FakeResizeObserver {
    observe() {}
    disconnect() {}
  }

  const doc = new FakeNode("#document", null, 9);
  doc.ownerDocument = doc;
  doc.readyState = "complete";
  doc.title = "Sample Watch Page - YouTube";
  doc.fullscreenElement = null;
  doc.documentElement = new FakeNode("html", doc);
  doc.body = new FakeNode("body", doc);
  doc.documentElement.appendChild(doc.body);
  doc.contains = (node) => FakeNode.prototype.contains.call(doc.documentElement, node);
  doc.createElement = (tag) => new FakeNode(tag, doc, 1);
  doc.createElementNS = (_ns, tag) => new FakeNode(tag, doc, 1);
  doc.createDocumentFragment = () => new FakeNode("#fragment", doc, 11);
  doc.querySelectorAll = (sel) => FakeNode.prototype.querySelectorAll.call(doc.documentElement, sel);
  doc.querySelector = (sel) => FakeNode.prototype.querySelector.call(doc.documentElement, sel);
  doc.addEventListener = (type, fn, opts = {}) => {
    if (!docListeners.has(type)) docListeners.set(type, []);
    docListeners.get(type).push(fn);
    if (opts && opts.signal) {
      opts.signal.addEventListener("abort", () => {
        const arr = docListeners.get(type) || [];
        const i = arr.indexOf(fn);
        if (i >= 0) arr.splice(i, 1);
      });
    }
  };
  doc.dispatchEvent = (evt) => {
    const event = typeof evt === "string" ? { type: evt } : evt;
    for (const fn of [...(docListeners.get(event.type) || [])]) fn(event);
  };

  const topRef = {};
  const win = {
    document: doc,
    location: { href: "https://example.com/watch?v=123" },
    innerWidth,
    innerHeight,
    self: inIframe ? { id: "frame" } : topRef,
    top: topRef,
    MutationObserver: FakeMutationObserver,
    ResizeObserver: FakeResizeObserver,
    requestAnimationFrame: (cb) => {
      cb();
      return 1;
    },
    getComputedStyle: (el) => el._computedStyle || { display: "block", visibility: "visible", opacity: "1" },
    addEventListener: (type, fn) => {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    },
    dispatchEvent: (evt) => {
      const event = typeof evt === "string" ? { type: evt } : evt;
      for (const fn of [...(winListeners.get(event.type) || [])]) fn(event);
    },
  };
  if (!inIframe) win.self = win.top;
  doc.defaultView = win;

  return { doc, win, observerInstances };
}

function makeOption(overrides = {}) {
  return {
    id: overrides.id || "opt-1",
    playerId: "p-1",
    url: overrides.url || "https://cdn.example.com/movie.mp4",
    mediaType: overrides.mediaType || "PROGRESSIVE",
    resourceType: overrides.resourceType || "combined",
    container: overrides.container !== undefined ? overrides.container : "mp4",
    format: "MP4",
    quality: overrides.quality || "1080p",
    label: "1080p — MP4",
    resourceLabel: "Video + Audio",
    meta: "1920×1080 · MP4",
    width: 1920,
    height: 1080,
    bitrate: 5000000,
    codecs: "avc1",
    sizeBytes: 10485760,
    sizeStr: "10.0 MB",
    title: overrides.title || "Movie",
    filename: overrides.filename || "Movie.mp4",
    isDrm: Boolean(overrides.isDrm),
    isLive: false,
    companionAudioUrl: null,
    variant: null,
  };
}

// ---------------------------------------------------------------------------
// Content & Overlay Tests
// ---------------------------------------------------------------------------

test("Utils & Normalizer reject blocked schemes and build clean MediaOption filenames", () => {
  assert.equal(U.isHttpUrl("blob:https://example.com/123"), false);
  assert.equal(U.isHttpUrl("data:video/mp4;base64,AAAA"), false);
  assert.equal(U.isHttpUrl("javascript:alert(1)"), false);
  assert.equal(U.isHttpUrl("https://cdn.example.com/video.mp4"), true);

  const cand = C.createCandidate({
    url: "https://cdn.example.com/video/clip.mp4",
    discoveryMethod: C.DISCOVERY_METHODS.DOM,
    mediaType: C.STREAM_TYPES.PROGRESSIVE,
    qualityHint: "1080p",
    title: "My\x07Holiday: Clip?",
    verified: true,
  });
  assert.ok(cand);
  const opt = N.toOption(cand, { title: "Fallback" });
  assert.equal(opt.container, "mp4");
  assert.equal(opt.filename, "My Holiday Clip.mp4");
});

test("Overlay transitions Connecting -> Sending request -> Request accepted on genuine acceptance", async () => {
  const { doc, win } = createFakeEnvironment();
  const video = doc.createElement("video");
  doc.body.appendChild(video);

  const stagesSeen = [];
  const overlay = new PyIDMVideoOverlay(
    video,
    async (opt, reportStage) => {
      stagesSeen.push(overlay.state);
      reportStage("sending");
      stagesSeen.push(overlay.state);
      return { ok: true, status: "enqueued" };
    },
    { document: doc, window: win }
  );

  overlay.setOptions([makeOption()], { state: DISCOVERY.READY });
  overlay.pillBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 10));

  assert.deepEqual(stagesSeen, [PILL_STATES.CONNECTING, PILL_STATES.SENDING]);
  assert.equal(overlay.state, PILL_STATES.ACCEPTED);
  assert.equal(overlay.labelEl.textContent, "Request accepted ✓");
  overlay.destroy();
});

test("Overlay distinguishes host-not-registered, forbidden, launcher-failed, connection-lost, invalid-response, rejected, and unavailable", async () => {
  const { doc, win } = createFakeEnvironment();
  const video = doc.createElement("video");
  doc.body.appendChild(video);

  const cases = [
    { errorCode: "HOST_NOT_REGISTERED", offline: false, reason: "Native host not registered", expectedLabel: "Host not registered ✕" },
    { errorCode: "HOST_FORBIDDEN", offline: false, reason: "Extension ID forbidden", expectedLabel: "Host access denied ✕" },
    { errorCode: "HOST_LAUNCH_FAILED", offline: false, reason: "Launcher failed", expectedLabel: "Host launcher failed ✕" },
    { errorCode: "CONNECTION_LOST", offline: false, reason: "Pipe closed", expectedLabel: "Connection lost ✕" },
    { errorCode: "INVALID_RESPONSE", offline: false, reason: "Malformed JSON", expectedLabel: "Invalid response ✕" },
    { errorCode: "REQUEST_CANCELLED", offline: false, reason: "Cancelled by user", expectedLabel: "Request rejected ✕" },
    { errorCode: "PYIDM_UNAVAILABLE", offline: true, reason: "Desktop app timed out", expectedLabel: "PyIDM unavailable ✕" },
  ];

  for (const tc of cases) {
    const overlay = new PyIDMVideoOverlay(
      video,
      async () => ({ ok: false, errorCode: tc.errorCode, offline: tc.offline, reason: tc.reason }),
      { document: doc, window: win }
    );
    overlay.setOptions([makeOption()], { state: DISCOVERY.READY });
    overlay.pillBtn.dispatchEvent({ type: "click" });
    await new Promise((r) => setTimeout(r, 10));

    assert.equal(overlay.state, PILL_STATES.FAILED);
    assert.equal(overlay.labelEl.textContent, tc.expectedLabel);
    assert.equal(overlay.bannerEl.textContent, tc.reason);
    overlay.destroy();
  }
});

test("Overlay renders rejection reasons strictly as textContent and blocks duplicate/stale dispatches", async () => {
  const { doc, win } = createFakeEnvironment();
  const video = doc.createElement("video");
  doc.body.appendChild(video);

  const resolvers = [];
  const overlay = new PyIDMVideoOverlay(
    video,
    () => new Promise((resolve) => resolvers.push(resolve)),
    { document: doc, window: win, requestTimeoutMs: 5000 }
  );

  const opt1 = makeOption({ id: "v1", url: "https://cdn.example.com/a.mp4", quality: "1080p" });
  const opt2 = makeOption({ id: "v2", url: "https://cdn.example.com/b.mp4", quality: "720p" });
  overlay.setOptions([opt1, opt2], { state: DISCOVERY.READY });

  const rows = overlay.optionsContainer.querySelectorAll(".pyidm-row");
  assert.equal(rows.length, 2);

  rows[0].dispatchEvent({ type: "click" });
  rows[0].dispatchEvent({ type: "click" }); // duplicate blocked while in-flight
  assert.equal(resolvers.length, 1);

  rows[1].dispatchEvent({ type: "click" });
  assert.equal(resolvers.length, 2);

  // Late failure on v1 must NOT overwrite v2
  resolvers[0]({ ok: false, errorCode: "REQUEST_REJECTED", reason: '<img src=x>Rejected A' });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(overlay.state, PILL_STATES.CONNECTING);

  resolvers[1]({ ok: true, status: "enqueued" });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(overlay.labelEl.textContent, "Request accepted ✓");

  // Direct XSS failure check
  overlay.setState(PILL_STATES.FAILED, '<img src=x onerror="alert(1)">Denied', { errorCode: "REQUEST_REJECTED" });
  assert.equal(overlay.bannerEl.childNodes.length, 0);
  assert.match(overlay.bannerEl.textContent, /<img src=x/);
  overlay.destroy();
});

test("Request timeout transitions to PyIDM unavailable", async () => {
  const { doc, win } = createFakeEnvironment();
  const video = doc.createElement("video");
  doc.body.appendChild(video);

  const overlay = new PyIDMVideoOverlay(video, () => new Promise(() => {}), {
    document: doc,
    window: win,
    requestTimeoutMs: 40,
  });
  overlay.setOptions([makeOption()], { state: DISCOVERY.READY });

  overlay.pillBtn.dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 80));

  assert.equal(overlay.labelEl.textContent, "PyIDM unavailable ✕");
  assert.match(overlay.bannerEl.textContent, /timed out/i);
  overlay.destroy();
});

test("DesktopClient handles port streaming stages, sendMessage fallback, and invalid response guard", async () => {
  // 1. Port-based stage streaming
  const portStages = [];
  const runtimeWithPort = {
    lastError: null,
    sendMessage: () => {},
    connect: () => {
      const msgListeners = [];
      const discListeners = [];
      return {
        onMessage: { addListener: (fn) => msgListeners.push(fn) },
        onDisconnect: { addListener: (fn) => discListeners.push(fn) },
        disconnect: () => {},
        postMessage: () => {
          queueMicrotask(() => {
            for (const fn of msgListeners) fn({ type: "STAGE", stage: "sending" });
            for (const fn of msgListeners) {
              fn({ type: "RESULT", response: { type: "DOWNLOAD_ACCEPTED", status: "prompted", download_id: "d1" } });
            }
          });
        },
      };
    },
  };

  const clientPort = new DesktopClient(new RuntimeChannel(runtimeWithPort));
  const resPort = await clientPort.sendDownload(makeOption(), "https://example.com/watch", (s) => portStages.push(s));
  assert.deepEqual(portStages, ["sending"]);
  assert.equal(resPort.ok, true);
  assert.equal(resPort.status, "prompted");

  // 2. Invalid empty object response MUST NOT be treated as success
  const runtimeBadResp = {
    lastError: null,
    sendMessage: (_msg, cb) => cb({ unexpected: true }),
  };
  const clientBad = new DesktopClient(new RuntimeChannel(runtimeBadResp));
  const resBad = await clientBad.sendDownload(makeOption(), "https://example.com/watch");
  assert.equal(resBad.ok, false);
  assert.equal(resBad.errorCode, ERROR_CODES.INVALID_RESPONSE);
});

// ---------------------------------------------------------------------------
// Service Worker Native Messaging Lifecycle Tests
// ---------------------------------------------------------------------------

test("Service worker classifies host not found, forbidden, launcher exit, invalid response, and repeated requests", async () => {
  function setupMockChrome(connectNativeImpl) {
    globalThis.chrome = {
      runtime: {
        lastError: null,
        connectNative: connectNativeImpl,
      },
    };
    serviceWorker._resetForTesting();
  }

  // 1. Host not registered ("Specified native messaging host not found.")
  setupMockChrome(() => {
    const onDisc = [];
    return {
      onMessage: { addListener: () => {} },
      onDisconnect: { addListener: (fn) => onDisc.push(fn) },
      postMessage: () => {
        queueMicrotask(() => {
          globalThis.chrome.runtime.lastError = { message: "Specified native messaging host not found." };
          for (const fn of onDisc) fn();
        });
      },
    };
  });
  const notFoundRes = await serviceWorker.sendToDesktop("ENQUEUE_MEDIA_DOWNLOAD", {
    url: "https://cdn.example.com/v.mp4",
  });
  assert.equal(notFoundRes.type, "DOWNLOAD_REJECTED");
  assert.equal(notFoundRes.error_code, serviceWorker.ERROR_CODES.HOST_NOT_REGISTERED);

  // 2. Forbidden origin
  setupMockChrome(() => {
    const onDisc = [];
    return {
      onMessage: { addListener: () => {} },
      onDisconnect: { addListener: (fn) => onDisc.push(fn) },
      postMessage: () => {
        queueMicrotask(() => {
          globalThis.chrome.runtime.lastError = { message: "Access to the specified native messaging host is forbidden." };
          for (const fn of onDisc) fn();
        });
      },
    };
  });
  const forbiddenRes = await serviceWorker.sendToDesktop("ENQUEUE_MEDIA_DOWNLOAD", {
    url: "https://cdn.example.com/v.mp4",
  });
  assert.equal(forbiddenRes.error_code, serviceWorker.ERROR_CODES.HOST_FORBIDDEN);

  // 3. Launcher failed ("Native host has exited.")
  setupMockChrome(() => {
    const onDisc = [];
    return {
      onMessage: { addListener: () => {} },
      onDisconnect: { addListener: (fn) => onDisc.push(fn) },
      postMessage: () => {
        queueMicrotask(() => {
          globalThis.chrome.runtime.lastError = { message: "Native host has exited." };
          for (const fn of onDisc) fn();
        });
      },
    };
  });
  const launchRes = await serviceWorker.sendToDesktop("ENQUEUE_MEDIA_DOWNLOAD", {
    url: "https://cdn.example.com/v.mp4",
  });
  assert.equal(launchRes.error_code, serviceWorker.ERROR_CODES.HOST_LAUNCH_FAILED);

  // 4. Healthy persistent nativePort handles repeated requests without reconnecting
  let connectCount = 0;
  setupMockChrome(() => {
    connectCount++;
    const onMsg = [];
    return {
      onMessage: { addListener: (fn) => onMsg.push(fn) },
      onDisconnect: { addListener: () => {} },
      postMessage: (msg) => {
        queueMicrotask(() => {
          for (const fn of onMsg) {
            fn({
              type: "DOWNLOAD_ACCEPTED",
              request_id: msg.request_id,
              download_id: `dl-${connectCount}-${msg.request_id}`,
              status: "enqueued",
            });
          }
        });
      },
    };
  });

  const ok1 = await serviceWorker.sendToDesktop("ENQUEUE_MEDIA_DOWNLOAD", { url: "https://cdn.example.com/1.mp4" });
  const ok2 = await serviceWorker.sendToDesktop("ENQUEUE_MEDIA_DOWNLOAD", { url: "https://cdn.example.com/2.mp4" });
  assert.equal(ok1.type, "DOWNLOAD_ACCEPTED");
  assert.equal(ok2.type, "DOWNLOAD_ACCEPTED");
  assert.equal(connectCount, 1);

  delete globalThis.chrome;
});

test("EXT-01: falls back to the loopback REST API once native messaging breaks, using credentials cached from an earlier successful round trip", async () => {
  function mockUnavailableChrome() {
    globalThis.chrome = { runtime: {} }; // no connectNative -> PYIDM_UNAVAILABLE
    serviceWorker._resetForTesting();
  }

  // 1. Never connected this session -> no cached credentials -> no fetch attempt at all.
  mockUnavailableChrome();
  let fetchCalls = 0;
  globalThis.fetch = () => {
    fetchCalls++;
    throw new Error("fetch should not be called without cached credentials");
  };
  const noCacheRes = await serviceWorker.sendToDesktop("ENQUEUE_MEDIA_DOWNLOAD", {
    url: "https://cdn.example.com/v.mp4",
  });
  assert.equal(noCacheRes.error_code, serviceWorker.ERROR_CODES.PYIDM_UNAVAILABLE);
  assert.equal(fetchCalls, 0);

  // 2. A credential-bearing response (e.g. an earlier PING) populates the cache.
  serviceWorker.cacheLoopbackCredentials({ loopback_api_port: 8743, loopback_api_key: "secret-1" });

  // 3. Native messaging is unavailable again; the cached credentials let it
  // fall back to POSTing the loopback REST API directly instead of just
  // giving up with PYIDM_UNAVAILABLE.
  let lastFetch = null;
  globalThis.fetch = async (url, init) => {
    lastFetch = { url, init };
    return {
      status: 200,
      json: async () => ({ status: "enqueued", download_id: "dl-rest-1", filename: "v.mp4" }),
    };
  };
  const fallbackRes = await serviceWorker.sendToDesktop("ENQUEUE_MEDIA_DOWNLOAD", {
    url: "https://cdn.example.com/v.mp4",
    filename: "v.mp4",
  });
  assert.equal(fallbackRes.type, "DOWNLOAD_ACCEPTED");
  assert.equal(fallbackRes.download_id, "dl-rest-1");
  assert.equal(lastFetch.url, "http://127.0.0.1:8743/api/v1/downloads");
  assert.equal(lastFetch.init.headers["X-PyIDM-Key"], "secret-1");
  const sentBody = JSON.parse(lastFetch.init.body);
  assert.equal(sentBody.url, "https://cdn.example.com/v.mp4");

  // 4. A "cancelled" REST response (dialog declined) maps to DOWNLOAD_REJECTED.
  globalThis.fetch = async () => ({
    status: 200,
    json: async () => ({ status: "cancelled" }),
  });
  const cancelledRes = await serviceWorker.sendToDesktop("ENQUEUE_MEDIA_DOWNLOAD", {
    url: "https://cdn.example.com/v.mp4",
  });
  assert.equal(cancelledRes.type, "DOWNLOAD_REJECTED");
  assert.equal(cancelledRes.error_code, serviceWorker.ERROR_CODES.REQUEST_CANCELLED);

  // 5. A 401 (stale/rotated secret) clears the cache so it stops being retried.
  globalThis.fetch = async () => ({
    status: 401,
    json: async () => ({ detail: "Invalid API key" }),
  });
  const authFailedRes = await serviceWorker.sendToDesktop("ENQUEUE_MEDIA_DOWNLOAD", {
    url: "https://cdn.example.com/v.mp4",
  });
  assert.equal(authFailedRes.error_code, "AUTH_FAILED");

  fetchCalls = 0;
  globalThis.fetch = () => {
    fetchCalls++;
    throw new Error("fetch should not be called after the cache was cleared");
  };
  const afterClearRes = await serviceWorker.sendToDesktop("ENQUEUE_MEDIA_DOWNLOAD", {
    url: "https://cdn.example.com/v.mp4",
  });
  assert.equal(afterClearRes.error_code, serviceWorker.ERROR_CODES.PYIDM_UNAVAILABLE);
  assert.equal(fetchCalls, 0);

  // 6. A rejection the host itself issued (a working channel, application-
  // level "no") must never trigger the REST fallback, unlike a broken-
  // channel error -- the host already answered, so retrying elsewhere would
  // just mask its answer.
  let onMsg = null;
  globalThis.chrome = {
    runtime: {
      lastError: null,
      connectNative: () => ({
        onMessage: { addListener: (fn) => (onMsg = fn) },
        onDisconnect: { addListener: () => {} },
        postMessage: (msg) =>
          queueMicrotask(() =>
            onMsg({
              type: "DOWNLOAD_REJECTED",
              request_id: msg.request_id,
              error_code: "DESKTOP_NOT_RUNNING",
              reason: "Desktop app is not running and a dialog is required.",
              loopback_api_port: 8743,
              loopback_api_key: "secret-2",
            })
          ),
      }),
    },
  };
  serviceWorker._resetForTesting();
  let restFetchCalled = false;
  globalThis.fetch = () => {
    restFetchCalled = true;
    throw new Error("fetch should not be called for an application-level rejection");
  };
  const rejectedRes = await serviceWorker.sendToDesktop("ENQUEUE_MEDIA_DOWNLOAD", {
    url: "https://cdn.example.com/v.mp4",
  });
  assert.equal(rejectedRes.error_code, "DESKTOP_NOT_RUNNING");
  assert.equal(restFetchCalled, false);

  delete globalThis.chrome;
  delete globalThis.fetch;
});

test("createPyIDM bootstrap wires coordinator, overlayManager, and iframe page URL end-to-end", async () => {
  const { doc, win } = createFakeEnvironment({ inIframe: true });
  const sent = [];
  const runtime = {
    lastError: null,
    onMessage: { addListener: () => {}, removeListener: () => {} },
    sendMessage: (msg, cb) => {
      if (msg.action === "FRAME_HELLO") {
        cb({ frameId: 2, parentFrameId: 0, tabTitle: "Outer Embed", tabUrl: "https://outer.example.com/watch" });
      } else if (msg.action === "QUERY_FRAME_MEDIA") {
        cb({ frameId: 2, observations: [] });
      } else if (msg.action === "START_DOWNLOAD") {
        sent.push(msg);
        cb({ type: "DOWNLOAD_ACCEPTED", status: "enqueued", download_id: "dl-99" });
      } else {
        cb({});
      }
    },
  };

  const video = doc.createElement("video");
  video.src = "https://cdn.example.com/embed.mp4";
  doc.body.appendChild(video);

  const app = createPyIDM({ document: doc, window: win, runtime });
  app.start();
  await new Promise((r) => setTimeout(r, 80));

  const players = app.registry.list();
  assert.equal(players.length, 1);
  const overlay = app.overlayManager.getOverlay(players[0].id);
  assert.ok(overlay);
  assert.equal(overlay.options.length, 1);

  await overlay.dispatchOption(overlay.options[0]);
  assert.equal(sent.length, 1);
  assert.equal(sent[0].payload.page_url, "https://outer.example.com/watch");
  assert.equal(overlay.labelEl.textContent, "Request accepted ✓");

  app.stop();
});

test("Overlay stays interactive in unsupported, waiting, scanning, and error states", () => {
  const { doc, win } = createFakeEnvironment();
  const video = doc.createElement("video");
  doc.body.appendChild(video);

  const overlay = new PyIDM.PyIDMVideoOverlay(video, async () => ({ ok: true }), { document: doc, window: win });

  for (const [state, reason, expectedRowTitle] of [
    ["unsupported", "DRM protected", "Not downloadable"],
    ["waiting", "Play the media", "Waiting for media…"],
    ["scanning", "Checking network", "Scanning for media…"],
    ["error", "Extractor failed", "Discovery error"],
  ]) {
    overlay.setOptions([], { state, reason });
    assert.equal(overlay.pillBtn.disabled, false, `pill should remain enabled in ${state} state`);
    overlay.handlePillClick();
    assert.equal(overlay.isMenuOpen, true, `menu should open in ${state} state`);
    assert.match(overlay.optionsContainer.textContent, new RegExp(expectedRowTitle));
    overlay.closeMenu();
  }

  overlay.destroy();
});

test("Overlay dispatches single downloadable option only when discovery is settled", () => {
  const { doc, win } = createFakeEnvironment();
  const video = doc.createElement("video");
  doc.body.appendChild(video);

  const dispatched = [];
  const overlay = new PyIDM.PyIDMVideoOverlay(
    video,
    async (opt) => {
      dispatched.push(opt.id);
      return { ok: true };
    },
    { document: doc, window: win }
  );

  const opt = makeOption({ id: "opt-single" });
  const drmOpt = makeOption({ id: "opt-drm", isDrm: true });

  // While scanning/partial, clicking pill opens menu instead of premature dispatch
  overlay.setOptions([opt], { state: "partial", reason: "Scanning..." });
  overlay.handlePillClick();
  assert.equal(dispatched.length, 0);
  assert.equal(overlay.isMenuOpen, true);
  overlay.closeMenu();

  // When settled (ready) and 1 downloadable option exists (even alongside a DRM option), dispatch directly
  overlay.setOptions([opt, drmOpt], { state: "ready", reason: "" });
  overlay.handlePillClick();
  assert.deepEqual(dispatched, ["opt-single"]);

  overlay.destroy();
});
