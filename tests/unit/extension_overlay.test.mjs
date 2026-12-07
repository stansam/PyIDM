import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const overlayMod = require("../../browser_extensions/src/content/ui/overlay.js");
const contentMod = require("../../browser_extensions/src/content/bootstrap.js");

const {
  MEDIA_TYPES,
  PILL_STATES,
  extractExtensionFromUrl,
  normalizeOption,
  PyIDMVideoOverlay,
} = overlayMod;

const {
  isEligibleAudioElement,
  isEligibleMediaElement,
  PyIDMOverlayCoordinator,
} = contentMod;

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

  appendChild(child) {
    if (child.parentNode) {
      child.parentNode.removeChild(child);
    }
    child.parentNode = this;
    child.parentElement = this.nodeType === 1 ? this : null;
    this.childNodes.push(child);
    return child;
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
    while (cur.parentNode) {
      cur = cur.parentNode;
    }
    return cur;
  }

  attachShadow({ mode }) {
    const root = new FakeNode("#shadow-root", this.ownerDocument, 11);
    root.host = this;
    if (mode === "open") {
      this.shadowRoot = root;
    } else {
      this._closedShadow = root;
    }
    return root;
  }

  getBoundingClientRect() {
    return { ...this._rect };
  }

  addEventListener(type, fn, opts = {}) {
    if (!this._listeners.has(type)) this._listeners.set(type, []);
    this._listeners.get(type).push(fn);
    if (opts && opts.signal) {
      opts.signal.addEventListener("abort", () => {
        this.removeEventListener(type, fn);
      });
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
    const list = this._listeners.get(event.type) || [];
    for (const fn of [...list]) {
      fn(event);
    }
  }

  _matchesSelector(sel) {
    if (sel === "*") return true;
    if (sel.startsWith(".")) return this.classList.contains(sel.slice(1));
    if (sel === "source[src]") return this.tagName === "SOURCE" && Boolean(this.src || this.getAttribute("src"));
    return this.tagName === sel.toUpperCase();
  }

  querySelectorAll(selector) {
    const selectors = selector.split(",").map((s) => s.trim()).filter(Boolean);
    const results = [];
    const walk = (node) => {
      for (const c of node.childNodes) {
        if (c.nodeType === 1 && selectors.some((s) => c._matchesSelector(s))) {
          results.push(c);
        }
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
  const listeners = new Map();
  const winListeners = new Map();
  const observerInstances = [];
  const resizeInstances = [];

  class FakeMutationObserver {
    constructor(cb) {
      this.cb = cb;
      this.targets = [];
      this.disconnected = false;
      observerInstances.push(this);
    }
    observe(target, opts) {
      this.targets.push({ target, opts });
    }
    disconnect() {
      this.disconnected = true;
    }
    trigger(records) {
      if (!this.disconnected) this.cb(records);
    }
  }

  class FakeResizeObserver {
    constructor(cb) {
      this.cb = cb;
      this.observed = [];
      this.disconnected = false;
      resizeInstances.push(this);
    }
    observe(el) {
      this.observed.push(el);
    }
    disconnect() {
      this.disconnected = true;
    }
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
  doc.querySelectorAll = (sel) => FakeNode.prototype.querySelectorAll.call(doc.documentElement, sel);
  doc.querySelector = (sel) => FakeNode.prototype.querySelector.call(doc.documentElement, sel);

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
    addEventListener: (type, fn, opts = {}) => {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
      if (opts && opts.signal) {
        opts.signal.addEventListener("abort", () => {
          const arr = winListeners.get(type) || [];
          const i = arr.indexOf(fn);
          if (i >= 0) arr.splice(i, 1);
        });
      }
    },
    dispatchEvent: (evt) => {
      const event = typeof evt === "string" ? { type: evt } : evt;
      for (const fn of [...(winListeners.get(event.type) || [])]) fn(event);
    },
    _winListeners: winListeners,
  };
  if (!inIframe) win.self = win.top;
  doc.defaultView = win;

  return { doc, win, observerInstances, resizeInstances };
}

function createFakeChromeRuntime(handler) {
  const messageListeners = [];
  const runtime = {
    lastError: null,
    onMessage: {
      addListener: (fn) => messageListeners.push(fn),
      removeListener: (fn) => {
        const i = messageListeners.indexOf(fn);
        if (i >= 0) messageListeners.splice(i, 1);
      },
      emit: (msg) => {
        for (const fn of [...messageListeners]) fn(msg);
      },
    },
    sendMessage: (msg, cb) => handler(msg, cb, runtime),
  };
  return runtime;
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

test("extractExtensionFromUrl handles query params, manifests, and MIME fallback without host leakage", () => {
  assert.equal(extractExtensionFromUrl("https://cdn.example.com/play?id=123", "mp4"), "mp4");
  assert.equal(
    extractExtensionFromUrl("https://cdn.example.com/play?id=123", "mp4", "video/webm; codecs=vp9"),
    "webm"
  );
  assert.equal(extractExtensionFromUrl("https://cdn.example.com/stream/master.m3u8?token=abc", "mp4"), "mp4");
  assert.equal(extractExtensionFromUrl("https://cdn.example.com/tracks/song.mp3?sig=1", "mp4"), "mp3");
});

test("normalizeOption enforces explicit media types and rejects PAGE_URL, blob, data, javascript", () => {
  assert.equal(
    normalizeOption({ url: "https://example.com/watch?v=1", media_type: MEDIA_TYPES.PAGE_URL }),
    null
  );
  assert.equal(normalizeOption({ url: "blob:https://example.com/abc-123", media_type: MEDIA_TYPES.PROGRESSIVE }), null);
  assert.equal(normalizeOption({ url: "data:video/mp4;base64,AAAA" }), null);
  assert.equal(normalizeOption({ url: "javascript:alert(1)" }), null);

  const valid = normalizeOption({
    url: "https://cdn.example.com/video/clip.mp4",
    media_type: MEDIA_TYPES.PROGRESSIVE,
    quality: "1080p",
    title: "My\x07Holiday: Clip?",
  });
  assert.ok(valid);
  assert.equal(valid.media_type, MEDIA_TYPES.PROGRESSIVE);
  assert.equal(valid.container, "mp4");
  assert.equal(valid.filename, "My Holiday Clip [1080p].mp4");
});

test("Single-item overlay hides chevron, uses 'Download this video' + SVG, and dispatches directly without opening menu", async () => {
  const { doc, win } = createFakeEnvironment();
  const video = doc.createElement("video");
  video.src = "https://cdn.example.com/movie.mp4";
  doc.body.appendChild(video);

  const dispatched = [];
  const overlay = new PyIDMVideoOverlay(
    video,
    async (opt) => {
      dispatched.push(opt);
      return { ok: true, type: "DOWNLOAD_ACCEPTED" };
    },
    { document: doc, window: win }
  );

  assert.equal(overlay.options.length, 1);
  assert.equal(overlay.labelEl.textContent, "Download this video");
  assert.ok(overlay.chevronEl.classList.contains("pyidm-hidden"));
  assert.ok(overlay.countEl.classList.contains("pyidm-hidden"));
  assert.equal(overlay.iconEl.tagName, "SVG");

  overlay.pillBtn.dispatchEvent({ type: "click" });
  assert.equal(overlay.isMenuOpen, false);
  await new Promise((r) => setTimeout(r, 10));

  assert.equal(dispatched.length, 1);
  assert.equal(dispatched[0].url, "https://cdn.example.com/movie.mp4");
  assert.equal(overlay.labelEl.textContent, "Sent to PyIDM ✓");
  overlay.destroy();
});

test("Multi-item overlay preserves >8 variants, displays count + chevron, and opens menu on click", () => {
  const { doc, win } = createFakeEnvironment();
  const video = doc.createElement("video");
  doc.body.appendChild(video);

  const overlay = new PyIDMVideoOverlay(video, async () => ({ ok: true }), { document: doc, window: win });
  const variants = Array.from({ length: 10 }, (_, idx) => ({
    id: `v_${idx}`,
    url: `https://cdn.example.com/v_${idx}.m3u8`,
    quality_label: `${360 + idx * 72}p`,
    container: "mp4",
    bitrate_bps: (idx + 1) * 500000,
  }));

  overlay.setVariants(variants);
  assert.equal(overlay.options.length, 10);
  assert.equal(overlay.countEl.textContent, "(10)");
  assert.equal(overlay.countEl.classList.contains("pyidm-hidden"), false);
  assert.equal(overlay.chevronEl.classList.contains("pyidm-hidden"), false);

  overlay.pillBtn.dispatchEvent({ type: "click" });
  assert.equal(overlay.isMenuOpen, true);
  assert.equal(overlay.optionsContainer.childNodes.length, 10);
  overlay.destroy();
});

test("MSE / blob video with no sniffed streams shows muted pill & waiting row and NEVER sends webpage URL", async () => {
  const { doc, win } = createFakeEnvironment();
  const video = doc.createElement("video");
  video.src = "blob:https://example.com/1111-2222";
  doc.body.appendChild(video);

  let called = false;
  const overlay = new PyIDMVideoOverlay(
    video,
    async () => {
      called = true;
      return { ok: true };
    },
    { document: doc, window: win }
  );

  assert.equal(overlay.options.length, 0);
  assert.equal(overlay.pillBtn.classList.contains("muted"), true);

  overlay.pillBtn.dispatchEvent({ type: "click" });
  assert.equal(overlay.isMenuOpen, true);
  assert.equal(overlay.optionsContainer.childNodes.length, 1);
  const infoRow = overlay.optionsContainer.childNodes[0];
  assert.equal(infoRow.classList.contains("is-disabled"), true);
  assert.match(infoRow.textContent, /No direct stream captured yet/);

  infoRow.dispatchEvent({ type: "click" });
  assert.equal(called, false);
  overlay.destroy();
});

test("XSS payloads in variant metadata and rejection reason render strictly as textContent", async () => {
  const { doc, win } = createFakeEnvironment();
  const video = doc.createElement("video");
  doc.body.appendChild(video);

  const overlay = new PyIDMVideoOverlay(
    video,
    async () => ({
      ok: false,
      offline: false,
      reason: '<img src=x onerror="window.xss=1">Blocked by server',
    }),
    { document: doc, window: win }
  );

  overlay.setVariants([
    {
      id: "xss1",
      url: "https://cdn.example.com/stream1.m3u8",
      quality_label: '<script>alert(1)</script>1080p',
      meta: '<svg onload=alert(1)>',
    },
    {
      id: "xss2",
      url: "https://cdn.example.com/stream2.m3u8",
      quality_label: "720p",
    },
  ]);

  const rows = overlay.optionsContainer.querySelectorAll(".pyidm-row");
  assert.equal(rows.length, 2);
  assert.equal(overlay.optionsContainer.querySelectorAll("img").length, 0);
  assert.equal(overlay.optionsContainer.querySelectorAll("script").length, 0);
  assert.equal(overlay.optionsContainer.querySelectorAll("svg").length, 0);

  // Trigger delivery failure and inspect banner
  rows[0].dispatchEvent({ type: "click" });
  await new Promise((r) => setTimeout(r, 15));

  assert.equal(overlay.labelEl.textContent, "Delivery failed ✕");
  assert.equal(overlay.bannerEl.childNodes.length, 0);
  assert.match(overlay.bannerEl.textContent, /<img src=x/);
  overlay.destroy();
});

test("Duplicate submission is prevented while in-flight, and stale responses do not overwrite newer state", async () => {
  const { doc, win } = createFakeEnvironment();
  const video = doc.createElement("video");
  doc.body.appendChild(video);

  const resolvers = [];
  const calls = [];
  const overlay = new PyIDMVideoOverlay(
    video,
    (opt) =>
      new Promise((resolve) => {
        calls.push(opt.url);
        resolvers.push(resolve);
      }),
    { document: doc, window: win, requestTimeoutMs: 5000 }
  );

  overlay.setVariants([
    { id: "v1", url: "https://cdn.example.com/a.m3u8", quality_label: "1080p" },
    { id: "v2", url: "https://cdn.example.com/b.m3u8", quality_label: "720p" },
  ]);

  const rows = overlay.optionsContainer.querySelectorAll(".pyidm-row");
  // Click variant A twice quickly -> duplicate blocked
  rows[0].dispatchEvent({ type: "click" });
  rows[0].dispatchEvent({ type: "click" });
  assert.equal(calls.length, 1);
  assert.equal(overlay.labelEl.textContent, "Sending...");

  // Click variant B while A is still pending
  rows[1].dispatchEvent({ type: "click" });
  assert.equal(calls.length, 2);

  // Resolve A late with failure -> stale response MUST NOT overwrite B's state
  resolvers[0]({ ok: false, offline: true, reason: "Late A failure" });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(overlay.labelEl.textContent, "Sending...");

  // Resolve B with success -> updates UI to success
  resolvers[1]({ ok: true, type: "DOWNLOAD_ACCEPTED" });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(overlay.labelEl.textContent, "Sent to PyIDM ✓");
  assert.equal(overlay.countEl.textContent, "(2)");
  overlay.destroy();
});

test("Request timeout transitions stuck sending state to offline actionable state", async () => {
  const { doc, win } = createFakeEnvironment();
  const video = doc.createElement("video");
  video.src = "https://cdn.example.com/clip.mp4";
  doc.body.appendChild(video);

  const overlay = new PyIDMVideoOverlay(
    video,
    () => new Promise(() => {}), // never resolves
    { document: doc, window: win, requestTimeoutMs: 40 }
  );

  overlay.pillBtn.dispatchEvent({ type: "click" });
  assert.equal(overlay.labelEl.textContent, "Sending...");

  await new Promise((r) => setTimeout(r, 80));
  assert.equal(overlay.labelEl.textContent, "PyIDM Offline ✕");
  assert.match(overlay.bannerEl.textContent, /timed out/i);
  overlay.destroy();
});

test("Fullscreen reparenting, bottom drop-up menu flip, and hover auto-hide behave correctly", async () => {
  const { doc, win } = createFakeEnvironment({ innerWidth: 1000, innerHeight: 700 });
  const playerWrapper = doc.createElement("div");
  const video = doc.createElement("video");
  video.src = "https://cdn.example.com/a.mp4";
  video._rect = { left: 20, top: 580, right: 420, bottom: 690, width: 400, height: 110 };
  playerWrapper.appendChild(video);
  doc.body.appendChild(playerWrapper);

  const overlay = new PyIDMVideoOverlay(video, async () => ({ ok: true }), {
    document: doc,
    window: win,
    hoverHideDelayMs: 50,
  });

  // Near bottom -> menu flips upward
  assert.equal(overlay.menuEl.classList.contains("drop-up"), true);

  // Fullscreen reparenting
  doc.fullscreenElement = playerWrapper;
  overlay.updatePosition();
  assert.equal(overlay.hostElement.parentNode, playerWrapper);

  doc.fullscreenElement = null;
  overlay.updatePosition();
  assert.equal(overlay.hostElement.parentNode, doc.body);

  // Hover reveal & auto-hide
  assert.equal(overlay.hostElement.classList.contains("pyidm-visible"), false);
  overlay.showTemporarily();
  assert.equal(overlay.hostElement.classList.contains("pyidm-visible"), true);

  await new Promise((r) => setTimeout(r, 90));
  assert.equal(overlay.hostElement.classList.contains("pyidm-visible"), false);
  overlay.destroy();
});

test("Coordinator handles open Shadow DOM, conditional <audio controls>, removal cleanup, per-video stream matching, and iframe context", async () => {
  const { doc, win, observerInstances } = createFakeEnvironment({ inIframe: true });
  const sentMessages = [];
  const runtime = createFakeChromeRuntime((msg, cb, rt) => {
    if (msg.action === "QUERY_TAB_STREAMS") {
      cb({
        variants: [
          { id: "h1", url: "https://cdn.example.com/1080.m3u8", quality_label: "1080p", container: "mp4" },
          { id: "h2", url: "https://cdn.example.com/720.m3u8", quality_label: "720p", container: "mp4" },
        ],
        media: [],
        tabTitle: "Outer Embed Page - Vimeo",
        tabUrl: "https://outer.example.com/video/99",
      });
    } else if (msg.action === "START_DOWNLOAD") {
      sentMessages.push(msg);
      cb({ type: "DOWNLOAD_ACCEPTED", status: "prompted" });
    }
  });

  // 1. Bare <audio> without controls -> ignored
  const hiddenAudio = doc.createElement("audio");
  hiddenAudio.src = "https://cdn.example.com/bg.mp3";
  doc.body.appendChild(hiddenAudio);

  // 2. <audio controls> without src -> ignored until src added
  const emptyAudio = doc.createElement("audio");
  emptyAudio.setAttribute("controls", "");
  doc.body.appendChild(emptyAudio);

  // 3. Valid <audio controls src=...> -> attached
  const musicAudio = doc.createElement("audio");
  musicAudio.setAttribute("controls", "");
  musicAudio.src = "https://cdn.example.com/song.mp3";
  musicAudio._rect = { left: 10, top: 10, right: 310, bottom: 50, width: 300, height: 40 };
  doc.body.appendChild(musicAudio);

  // 4. Primary playing <video> inside open Shadow DOM
  const customHost = doc.createElement("custom-player");
  const openShadow = customHost.attachShadow({ mode: "open" });
  const mainVideo = doc.createElement("video");
  mainVideo.paused = false;
  mainVideo.ended = false;
  mainVideo._rect = { left: 50, top: 60, right: 850, bottom: 510, width: 800, height: 450 };
  openShadow.appendChild(mainVideo);
  doc.body.appendChild(customHost);

  // 5. Tiny muted preview loop <video>
  const previewVideo = doc.createElement("video");
  previewVideo.muted = true;
  previewVideo.loop = true;
  previewVideo.duration = 4;
  previewVideo.src = "https://cdn.example.com/preview.mp4";
  previewVideo._rect = { left: 10, top: 520, right: 170, bottom: 610, width: 160, height: 90 };
  doc.body.appendChild(previewVideo);

  // 6. Closed shadow root custom element -> gracefully ignored
  const closedHost = doc.createElement("closed-player");
  closedHost.attachShadow({ mode: "closed" });
  doc.body.appendChild(closedHost);

  assert.equal(isEligibleAudioElement(hiddenAudio), false);
  assert.equal(isEligibleAudioElement(emptyAudio), false);
  assert.equal(isEligibleMediaElement(musicAudio), true);

  const coordinator = new PyIDMOverlayCoordinator({
    document: doc,
    window: win,
    runtime,
    OverlayClass: PyIDMVideoOverlay,
  });
  coordinator.start();

  // Only musicAudio, mainVideo, previewVideo should have overlays (3 total)
  assert.equal(coordinator.overlays.size, 3);

  const audioOverlay = coordinator.overlayMap.get(musicAudio);
  const mainOverlay = coordinator.overlayMap.get(mainVideo);
  const previewOverlay = coordinator.overlayMap.get(previewVideo);

  // Audio overlay gets ONLY its mp3, NOT video HLS variants
  assert.equal(audioOverlay.options.length, 1);
  assert.equal(audioOverlay.labelEl.textContent, "Download this audio");

  // Primary video gets HLS variants; preview video only gets its own mp4
  assert.equal(mainOverlay.options.length, 2);
  assert.equal(previewOverlay.options.length, 1);
  assert.equal(previewOverlay.options[0].url, "https://cdn.example.com/preview.mp4");

  // In iframe: title uses tabTitle and page_url uses tabUrl
  assert.equal(mainOverlay.getActualMediaTitle(), "Outer Embed Page");
  await mainOverlay.dispatchOption(mainOverlay.options[0]);
  assert.equal(sentMessages.length, 1);
  assert.equal(sentMessages[0].payload.page_url, "https://outer.example.com/video/99");

  // Pointermove over mainVideo reveals mainOverlay (simulating player overlay div covering <video>)
  doc.dispatchEvent({ type: "pointermove", clientX: 200, clientY: 200 });
  assert.equal(mainOverlay.hostElement.classList.contains("pyidm-visible"), true);

  // Dynamic <source> added to emptyAudio makes it eligible
  const dynSrc = doc.createElement("source");
  dynSrc.setAttribute("src", "https://cdn.example.com/podcast.mp3");
  emptyAudio.appendChild(dynSrc);
  observerInstances[0].trigger([
    { type: "childList", target: emptyAudio, addedNodes: [dynSrc], removedNodes: [] },
  ]);
  assert.equal(coordinator.overlays.has(coordinator.overlayMap.get(emptyAudio)), true);

  // Removing customHost cleans up shadow-DOM mainOverlay
  doc.body.removeChild(customHost);
  observerInstances[0].trigger([
    { type: "childList", target: doc.body, addedNodes: [], removedNodes: [customHost] },
  ]);
  assert.equal(mainOverlay.isDestroyed, true);
  assert.equal(coordinator.overlays.has(mainOverlay), false);

  // chrome.runtime.lastError handling in QUERY_TAB_STREAMS & sendDownloadRequest
  runtime.lastError = { message: "Extension context invalidated." };
  const qRes = await coordinator.queryTabStreams(true);
  assert.equal(qRes, null);
  const dRes = await coordinator.sendDownloadRequest(previewOverlay.options[0]);
  assert.equal(dRes.ok, false);
  assert.equal(dRes.offline, true);
  assert.match(dRes.reason, /invalidated/i);

  coordinator.destroy();
  assert.equal(coordinator.overlays.size, 0);
});
