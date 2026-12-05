/**
 * PyIDM Browser Content Script Coordinator
 * Discovers <video> and eligible <audio controls> elements (including open Shadow DOMs),
 * coordinates per-frame lifecycle/events, matches sniffed streams to primary media,
 * and bridges downloads safely to the background worker.
 */

(function (globalScope) {
  "use strict";

  const STREAM_QUERY_COOLDOWN_MS = 1200;
  const POINTER_MOVE_THROTTLE_MS = 60;
  const DEFAULT_REQUEST_TIMEOUT_MS = 8000;

  function isEligibleAudioElement(el) {
    if (!el || el.tagName !== "AUDIO") return false;
    if (!el.hasAttribute || !el.hasAttribute("controls")) return false;

    const directSrc = el.currentSrc || el.src || el.getAttribute("src");
    if (directSrc && directSrc.trim()) {
      return true;
    }
    if (typeof el.querySelector === "function" && el.querySelector("source[src]")) {
      return true;
    }
    if ((typeof el.readyState === "number" && el.readyState > 0) || el.paused === false) {
      return true;
    }
    return false;
  }

  function isEligibleMediaElement(el) {
    if (!el || el.nodeType !== 1) return false;
    if (el.tagName === "VIDEO") return true;
    if (el.tagName === "AUDIO") return isEligibleAudioElement(el);
    return false;
  }

  function getMediaElementUrls(el) {
    const urls = new Set();
    if (!el) return urls;
    const direct = el.currentSrc || el.src || (el.getAttribute && el.getAttribute("src"));
    if (direct && typeof direct === "string" && !direct.startsWith("blob:")) {
      urls.add(direct);
    }
    if (typeof el.querySelectorAll === "function") {
      const sources = el.querySelectorAll("source");
      for (const s of sources) {
        const sUrl = s.src || (s.getAttribute && s.getAttribute("src"));
        if (sUrl && !sUrl.startsWith("blob:")) {
          urls.add(sUrl);
        }
      }
    }
    return urls;
  }

  function isLikelyPreviewLoop(videoEl, rect) {
    if (!videoEl || videoEl.tagName !== "VIDEO") return false;
    if (rect && (rect.width < 200 || rect.height < 140)) return true;
    if (videoEl.muted && videoEl.loop && typeof videoEl.duration === "number" && videoEl.duration > 0 && videoEl.duration < 8) {
      return true;
    }
    return false;
  }

  class PyIDMOverlayCoordinator {
    constructor(options = {}) {
      this.doc = options.document || document;
      this.win = options.window || (this.doc && this.doc.defaultView) || globalScope;
      this.runtime = options.runtime || (typeof chrome !== "undefined" ? chrome.runtime : null);
      this.OverlayClass = options.OverlayClass || (this.win && this.win.PyIDMVideoOverlay) || globalScope.PyIDMVideoOverlay;
      this.requestTimeoutMs = typeof options.requestTimeoutMs === "number" ? options.requestTimeoutMs : DEFAULT_REQUEST_TIMEOUT_MS;

      this.overlayMap = new WeakMap();
      this.overlays = new Set();
      this.observedShadowRoots = new WeakSet();
      this.shadowObservers = [];

      this.tabVariants = [];
      this.tabMedia = [];
      this.frameContext = { tabTitle: "", tabUrl: "" };

      this._lastQueryAt = 0;
      this._lastPointerMoveAt = 0;
      this._rafScheduled = false;
      this._abortController = typeof AbortController !== "undefined" ? new AbortController() : null;
      this._rootObserver = null;
      this._started = false;
    }

    _listenerOpts(extra = {}) {
      if (this._abortController) {
        return { ...extra, signal: this._abortController.signal };
      }
      return extra;
    }

    start() {
      if (this._started) return;
      this._started = true;

      this._bindGlobalEvents();
      this._bindRuntimeMessages();

      if (this.doc.readyState === "loading") {
        this.doc.addEventListener(
          "DOMContentLoaded",
          () => {
            this.scanSubtree(this.doc.documentElement || this.doc);
            this._observeRoot(this.doc.documentElement);
          },
          this._listenerOpts({ once: true })
        );
      } else {
        this.scanSubtree(this.doc.documentElement || this.doc);
        this._observeRoot(this.doc.documentElement);
      }

      this.queryTabStreams(true);
    }

    _bindGlobalEvents() {
      const scheduleUpdate = () => this.schedulePositionUpdate();

      this.doc.addEventListener("scroll", scheduleUpdate, this._listenerOpts({ capture: true, passive: true }));
      this.win.addEventListener("resize", scheduleUpdate, this._listenerOpts({ passive: true }));
      this.doc.addEventListener("fullscreenchange", scheduleUpdate, this._listenerOpts());
      this.doc.addEventListener("webkitfullscreenchange", scheduleUpdate, this._listenerOpts());

      this.doc.addEventListener(
        "click",
        (e) => {
          for (const overlay of this.overlays) {
            if (overlay.isMenuOpen && !overlay.containsEventTarget(e.target)) {
              overlay.closeMenu();
            }
          }
        },
        this._listenerOpts({ capture: true })
      );

      this.doc.addEventListener(
        "pointermove",
        (e) => this._handlePointerMove(e),
        this._listenerOpts({ passive: true })
      );

      // Capture-phase media events discover elements even inside newly-populated open Shadow DOMs
      const onMediaActivity = (e) => {
        const target = e.target;
        if (target && (target.tagName === "VIDEO" || target.tagName === "AUDIO")) {
          this.handleElement(target);
          const overlay = this.overlayMap.get(target);
          if (overlay) {
            overlay.refreshOptions();
            overlay.updatePosition();
          }
          this.queryTabStreams(false);
        }
      };

      this.doc.addEventListener("loadedmetadata", onMediaActivity, this._listenerOpts({ capture: true }));
      this.doc.addEventListener("play", onMediaActivity, this._listenerOpts({ capture: true }));
    }

    _bindRuntimeMessages() {
      if (!this.runtime || !this.runtime.onMessage || typeof this.runtime.onMessage.addListener !== "function") {
        return;
      }

      this._runtimeListener = (message) => {
        if (!message || typeof message !== "object") return;
        if (message.action === "STREAM_VARIANTS_UPDATED" && Array.isArray(message.variants)) {
          this.tabVariants = message.variants;
          this.distributeStreams();
        } else if (message.action === "MEDIA_SNIFFED" && message.mediaItem) {
          const exists = this.tabMedia.some((m) => m.url === message.mediaItem.url);
          if (!exists) {
            this.tabMedia = [message.mediaItem, ...this.tabMedia];
            this.distributeStreams();
          }
        }
      };

      this.runtime.onMessage.addListener(this._runtimeListener);
    }

    _handlePointerMove(e) {
      const now = Date.now();
      if (now - this._lastPointerMoveAt < POINTER_MOVE_THROTTLE_MS) {
        return;
      }
      this._lastPointerMoveAt = now;

      const x = e.clientX;
      const y = e.clientY;
      if (typeof x !== "number" || typeof y !== "number") return;

      for (const overlay of this.overlays) {
        if (overlay.isDestroyed) {
          this.overlays.delete(overlay);
          continue;
        }
        const rect = overlay.video.getBoundingClientRect();
        const insideMedia = x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom;
        if (insideMedia && overlay._isMediaVisible(rect)) {
          overlay.showTemporarily();
          this.queryTabStreams(false);
        }
      }
    }

    schedulePositionUpdate() {
      if (this._rafScheduled) return;
      this._rafScheduled = true;
      const raf =
        typeof this.win.requestAnimationFrame === "function"
          ? this.win.requestAnimationFrame.bind(this.win)
          : (cb) => setTimeout(cb, 16);

      raf(() => {
        this._rafScheduled = false;
        for (const overlay of Array.from(this.overlays)) {
          overlay.updatePosition();
          if (overlay.isDestroyed) {
            this.overlays.delete(overlay);
          }
        }
      });
    }

    _observeRoot(rootNode) {
      const ObserverCtor = this.win.MutationObserver || globalScope.MutationObserver;
      if (!rootNode || !ObserverCtor) return;

      const observer = new ObserverCtor((mutations) => {
        for (const m of mutations) {
          if (m.type === "childList") {
            for (const node of m.addedNodes) {
              if (node && node.nodeType === 1) {
                if (node.tagName === "SOURCE" && m.target && m.target.nodeType === 1) {
                  this._onMediaAttributeChanged(m.target);
                } else {
                  this.scanSubtree(node);
                }
              }
            }
            for (const node of m.removedNodes) {
              if (node && node.nodeType === 1) {
                if (node.tagName === "SOURCE" && m.target && m.target.nodeType === 1) {
                  this._onMediaAttributeChanged(m.target);
                } else {
                  this._cleanupSubtree(node);
                }
              }
            }
          } else if (m.type === "attributes") {
            const target = m.target;
            if (!target || target.nodeType !== 1) continue;
            if (target.tagName === "VIDEO" || target.tagName === "AUDIO") {
              this._onMediaAttributeChanged(target);
            } else if (target.tagName === "SOURCE" && target.parentElement) {
              this._onMediaAttributeChanged(target.parentElement);
            }
          }
        }
      });

      observer.observe(rootNode, {
        childList: true,
        subtree: true,
        attributes: true,
        attributeFilter: ["src", "controls"],
      });

      if (rootNode === this.doc.documentElement) {
        this._rootObserver = observer;
      } else {
        this.shadowObservers.push(observer);
      }
    }

    _onMediaAttributeChanged(mediaEl) {
      if (isEligibleMediaElement(mediaEl)) {
        this.handleElement(mediaEl);
        const overlay = this.overlayMap.get(mediaEl);
        if (overlay) {
          overlay.refreshOptions();
          overlay.updatePosition();
          this.distributeStreams();
        }
      } else {
        const existing = this.overlayMap.get(mediaEl);
        if (existing) {
          existing.destroy();
          this.overlays.delete(existing);
          this.overlayMap.delete(mediaEl);
        }
      }
    }

    scanSubtree(rootNode) {
      if (!rootNode) return;

      if (rootNode.nodeType === 1) {
        if (isEligibleMediaElement(rootNode)) {
          this.handleElement(rootNode);
        }
        if (rootNode.shadowRoot) {
          this._attachShadowRoot(rootNode.shadowRoot);
        }
      }

      if (typeof rootNode.querySelectorAll !== "function") return;

      const mediaNodes = rootNode.querySelectorAll("video, audio");
      for (const el of mediaNodes) {
        if (isEligibleMediaElement(el)) {
          this.handleElement(el);
        }
      }

      // Traverse open Shadow DOMs inside this subtree only
      const allElements = rootNode.querySelectorAll("*");
      for (const el of allElements) {
        if (el.shadowRoot) {
          this._attachShadowRoot(el.shadowRoot);
        }
      }
    }

    _attachShadowRoot(shadowRoot) {
      if (!shadowRoot || this.observedShadowRoots.has(shadowRoot)) return;
      this.observedShadowRoots.add(shadowRoot);
      this.scanSubtree(shadowRoot);
      this._observeRoot(shadowRoot);
    }

    _cleanupSubtree(rootNode) {
      if (!rootNode || (rootNode.nodeType !== 1 && rootNode.nodeType !== 11)) return;

      const tryRemove = (el) => {
        const overlay = this.overlayMap.get(el);
        if (overlay) {
          overlay.destroy();
          this.overlays.delete(overlay);
          this.overlayMap.delete(el);
        }
      };

      if (rootNode.nodeType === 1 && (rootNode.tagName === "VIDEO" || rootNode.tagName === "AUDIO")) {
        tryRemove(rootNode);
      }
      if (rootNode.shadowRoot) {
        this._cleanupSubtree(rootNode.shadowRoot);
      }
      if (typeof rootNode.querySelectorAll === "function") {
        const nested = rootNode.querySelectorAll("video, audio");
        for (const el of nested) {
          tryRemove(el);
        }
        const allEls = rootNode.querySelectorAll("*");
        for (const el of allEls) {
          if (el.shadowRoot) {
            this._cleanupSubtree(el.shadowRoot);
          }
        }
      }
    }

    handleElement(mediaEl) {
      if (!isEligibleMediaElement(mediaEl)) return null;
      if (this.overlayMap.has(mediaEl)) {
        return this.overlayMap.get(mediaEl);
      }

      const overlay = new this.OverlayClass(
        mediaEl,
        (option) => this.sendDownloadRequest(option),
        {
          document: this.doc,
          window: this.win,
          requestTimeoutMs: this.requestTimeoutMs,
          standaloneListeners: false,
          onBeforeToggle: () => this.queryTabStreams(false),
        }
      );

      overlay.setFrameContext(this.frameContext);
      this.overlayMap.set(mediaEl, overlay);
      this.overlays.add(overlay);
      this.distributeStreams();
      return overlay;
    }

    _selectPrimaryVideoOverlay() {
      let bestPlaying = null;
      let bestPlayingArea = -1;
      let bestNonPreview = null;
      let bestNonPreviewArea = -1;
      let bestAny = null;
      let bestAnyArea = -1;

      for (const overlay of this.overlays) {
        if (overlay.isDestroyed || overlay.isAudioElement) continue;
        const rect = overlay.video.getBoundingClientRect();
        if (!overlay._isMediaVisible(rect)) continue;

        const area = rect.width * rect.height;
        const isPlaying = !overlay.video.paused && !overlay.video.ended;
        const isPreview = isLikelyPreviewLoop(overlay.video, rect);

        if (isPlaying && !isPreview && area > bestPlayingArea) {
          bestPlaying = overlay;
          bestPlayingArea = area;
        }
        if (!isPreview && area > bestNonPreviewArea) {
          bestNonPreview = overlay;
          bestNonPreviewArea = area;
        }
        if (area > bestAnyArea) {
          bestAny = overlay;
          bestAnyArea = area;
        }
      }

      return bestPlaying || bestNonPreview || bestAny;
    }

    distributeStreams() {
      const primaryVideoOverlay = this._selectPrimaryVideoOverlay();

      for (const overlay of Array.from(this.overlays)) {
        if (overlay.isDestroyed) {
          this.overlays.delete(overlay);
          continue;
        }

        overlay.setFrameContext(this.frameContext);
        const elementUrls = getMediaElementUrls(overlay.video);
        const directMatches = this.tabMedia.filter((m) => elementUrls.has(m.url));

        if (overlay.isAudioElement) {
          const audioMedia = directMatches.length > 0
            ? directMatches
            : this.tabMedia.filter(
                (m) =>
                  m.media_type === "AUDIO_ONLY" ||
                  (typeof m.mimeType === "string" && m.mimeType.toLowerCase().startsWith("audio/"))
              );
          overlay.setStreams([], audioMedia);
          continue;
        }

        if (overlay === primaryVideoOverlay || !primaryVideoOverlay) {
          const remainingMedia = this.tabMedia.filter((m) => !elementUrls.has(m.url));
          overlay.setStreams(this.tabVariants, directMatches.concat(remainingMedia));
        } else {
          // Secondary / preview video receives only its own direct media matches
          overlay.setStreams([], directMatches);
        }
      }
    }

    queryTabStreams(force = false) {
      if (!this.runtime || typeof this.runtime.sendMessage !== "function") {
        return Promise.resolve(null);
      }

      const now = Date.now();
      if (!force && now - this._lastQueryAt < STREAM_QUERY_COOLDOWN_MS) {
        return Promise.resolve(null);
      }
      this._lastQueryAt = now;

      return new Promise((resolve) => {
        try {
          this.runtime.sendMessage({ action: "QUERY_TAB_STREAMS" }, (response) => {
            const lastErr = this.runtime && this.runtime.lastError;
            if (lastErr) {
              resolve(null);
              return;
            }
            if (response && typeof response === "object") {
              if (Array.isArray(response.variants)) {
                this.tabVariants = response.variants;
              }
              if (Array.isArray(response.media)) {
                this.tabMedia = response.media;
              }
              this.frameContext = {
                tabTitle: typeof response.tabTitle === "string" ? response.tabTitle : this.frameContext.tabTitle,
                tabUrl: typeof response.tabUrl === "string" ? response.tabUrl : this.frameContext.tabUrl,
              };
              this.distributeStreams();
            }
            resolve(response || null);
          });
        } catch (err) {
          resolve(null);
        }
      });
    }

    sendDownloadRequest(option) {
      if (!this.runtime || typeof this.runtime.sendMessage !== "function") {
        return Promise.resolve({
          ok: false,
          offline: true,
          reason: "Extension messaging runtime unavailable.",
        });
      }

      const pageUrl =
        (this.win && this.win.self !== this.win.top && this.frameContext.tabUrl) ||
        (this.win && this.win.location && this.win.location.href) ||
        "";

      return new Promise((resolve) => {
        let settled = false;
        const timerId = setTimeout(() => {
          if (settled) return;
          settled = true;
          resolve({
            ok: false,
            offline: true,
            reason: "Request timed out — PyIDM desktop app did not respond.",
          });
        }, this.requestTimeoutMs);

        try {
          this.runtime.sendMessage(
            {
              action: "START_DOWNLOAD",
              payload: {
                url: option.url,
                title: option.title,
                filename: option.filename,
                container: option.container,
                quality: option.quality,
                size_str: option.size_str,
                media_type: option.media_type,
                page_url: pageUrl,
              },
            },
            (response) => {
              if (settled) return;
              settled = true;
              clearTimeout(timerId);

              const lastErr = this.runtime && this.runtime.lastError;
              if (lastErr) {
                resolve({
                  ok: false,
                  offline: true,
                  reason: lastErr.message || "Extension background worker unavailable.",
                });
                return;
              }

              if (!response || typeof response !== "object") {
                resolve({
                  ok: false,
                  offline: true,
                  reason: "Empty response from PyIDM background worker.",
                });
                return;
              }

              if (
                response.type === "DOWNLOAD_ACCEPTED" ||
                response.status === "prompted" ||
                response.status === "enqueued"
              ) {
                resolve({ ok: true, ...response });
                return;
              }

              const reason = typeof response.reason === "string" ? response.reason : "Download rejected by PyIDM.";
              const offline = /not running|disconnected|offline|unavailable/i.test(reason);
              resolve({ ok: false, offline, reason, ...response });
            }
          );
        } catch (err) {
          if (settled) return;
          settled = true;
          clearTimeout(timerId);
          resolve({
            ok: false,
            offline: true,
            reason: (err && err.message) || "Extension context invalidated. Reload the page.",
          });
        }
      });
    }

    destroy() {
      if (this._abortController) {
        this._abortController.abort();
      }
      if (this._rootObserver) {
        this._rootObserver.disconnect();
        this._rootObserver = null;
      }
      for (const obs of this.shadowObservers) {
        obs.disconnect();
      }
      this.shadowObservers = [];

      if (
        this._runtimeListener &&
        this.runtime &&
        this.runtime.onMessage &&
        typeof this.runtime.onMessage.removeListener === "function"
      ) {
        this.runtime.onMessage.removeListener(this._runtimeListener);
      }

      for (const overlay of Array.from(this.overlays)) {
        overlay.destroy();
      }
      this.overlays.clear();
      this._started = false;
    }
  }

  // Auto-start in browser page context; export classes/helpers for Node tests
  if (typeof window !== "undefined" && typeof document !== "undefined" && typeof chrome !== "undefined") {
    const coordinator = new PyIDMOverlayCoordinator();
    coordinator.start();
    window.__pyidmCoordinator = coordinator;
  }

  if (globalScope) {
    globalScope.PyIDMOverlayCoordinator = PyIDMOverlayCoordinator;
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = {
      isEligibleAudioElement,
      isEligibleMediaElement,
      getMediaElementUrls,
      isLikelyPreviewLoop,
      PyIDMOverlayCoordinator,
    };
  }
})(typeof window !== "undefined" ? window : globalThis);
