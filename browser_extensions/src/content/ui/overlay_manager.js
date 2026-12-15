/**
 * PyIDM OverlayManager — UI-side counterpart of the DiscoveryCoordinator.
 *
 * Owns one PyIDMVideoOverlay per player and all viewport/hover plumbing (scroll, resize,
 * fullscreen, outside click, pointer hit-testing). It consumes coordinator events and forwards
 * chosen MediaOptions to the desktop through DesktopClient. It performs no media discovery.
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});
  const M = PyIDM.mediaUtils;

  const POINTER_MOVE_THROTTLE_MS = 60;

  class OverlayManager {
    constructor({ coordinator, desktopClient, document: doc, window: win, OverlayClass, requestTimeoutMs = 68000 } = {}) {
      this.coordinator = coordinator;
      this.desktop = desktopClient;
      this.doc = doc;
      this.win = win;
      this.OverlayClass = OverlayClass || PyIDM.PyIDMVideoOverlay;
      this.requestTimeoutMs = requestTimeoutMs;
      this.overlays = new Map(); // playerId -> overlay
      this._unsubs = [];
      this._abort = typeof AbortController !== "undefined" ? new AbortController() : null;
      this._rafScheduled = false;
      this._lastPointerMoveAt = 0;
      this._started = false;
    }

    start() {
      if (this._started) return;
      this._started = true;
      const c = this.coordinator;
      this._unsubs.push(
        c.on("player-added", (player) => this._ensureOverlay(player)),
        c.on("player-removed", (player) => this._removeOverlay(player.id)),
        c.on("options", (player, options, status) => {
          const overlay = this._ensureOverlay(player);
          if (overlay) overlay.setOptions(options, status);
        })
      );
      for (const player of c.registry.list()) this._ensureOverlay(player);
      this._bindGlobalEvents();
    }

    stop() {
      for (const u of this._unsubs.splice(0)) u();
      if (this._abort) this._abort.abort();
      for (const id of Array.from(this.overlays.keys())) this._removeOverlay(id);
      this._started = false;
    }

    getOverlay(playerId) {
      return this.overlays.get(playerId) || null;
    }

    _opts(extra = {}) {
      return this._abort ? Object.assign({}, extra, { signal: this._abort.signal }) : extra;
    }

    _ensureOverlay(player) {
      if (!player || !player.element) return null;
      // S4B: Respect centralized eligibility decision.
      const info = this.coordinator.registry.describe(player);
      if (!info.eligible) return null;

      let overlay = this.overlays.get(player.id);
      if (overlay && !overlay.isDestroyed && overlay.video === player.element) return overlay;
      if (overlay) overlay.destroy();

      overlay = new this.OverlayClass(player.element, (option, reportStage) => this._send(option, reportStage), {
        document: this.doc,
        window: this.win,
        requestTimeoutMs: this.requestTimeoutMs,
        onBeforeToggle: () => this.coordinator.requestScan("menu-open"),
      });
      this.overlays.set(player.id, overlay);
      const current = this.coordinator.getResult(player.id);
      overlay.setOptions(current.options, current.status);
      return overlay;
    }

    _removeOverlay(playerId) {
      const overlay = this.overlays.get(playerId);
      if (overlay) overlay.destroy();
      this.overlays.delete(playerId);
    }

    _pageUrl() {
      const frame = this.coordinator.getFrameContext();
      let inIframe = false;
      try {
        inIframe = this.win.self !== this.win.top;
      } catch (_err) {
        inIframe = true;
      }
      // The referring page for the desktop app is the tab's URL when the player sits in an iframe.
      return (inIframe && frame.tabUrl) || (this.win.location && this.win.location.href) || "";
    }

    _send(option, reportStage) {
      if (!this.desktop) {
        return Promise.resolve({
          ok: false,
          errorCode: "PYIDM_UNAVAILABLE",
          offline: true,
          reason: "Desktop bridge unavailable.",
        });
      }
      return this.desktop.sendDownload(option, this._pageUrl(), reportStage);
    }

    _bindGlobalEvents() {
      const schedule = () => this.schedulePositionUpdate();
      this.doc.addEventListener("scroll", schedule, this._opts({ capture: true, passive: true }));
      this.win.addEventListener("resize", schedule, this._opts({ passive: true }));
      this.doc.addEventListener("fullscreenchange", schedule, this._opts());
      this.doc.addEventListener("webkitfullscreenchange", schedule, this._opts());

      this.doc.addEventListener(
        "click",
        (e) => {
          for (const overlay of this.overlays.values()) {
            if (overlay.isMenuOpen && !overlay.containsEventTarget(e.target)) overlay.closeMenu();
          }
        },
        this._opts({ capture: true })
      );

      this.doc.addEventListener("pointermove", (e) => this._handlePointerMove(e), this._opts({ passive: true }));
    }

    _handlePointerMove(e) {
      const now = Date.now();
      if (now - this._lastPointerMoveAt < POINTER_MOVE_THROTTLE_MS) return;
      this._lastPointerMoveAt = now;
      const x = e.clientX;
      const y = e.clientY;
      if (typeof x !== "number" || typeof y !== "number") return;

      for (const [id, overlay] of this.overlays) {
        if (overlay.isDestroyed) {
          this.overlays.delete(id);
          continue;
        }
        const rect = overlay.video.getBoundingClientRect();
        const inside = x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom;
        if (inside && M.isMediaVisible(overlay.video, this.win, rect)) {
          overlay.updatePosition();
          overlay.showTemporarily();
          this.coordinator.requestScan("hover");
        }
      }
    }

    schedulePositionUpdate() {
      if (this._rafScheduled) return;
      this._rafScheduled = true;
      const raf = typeof this.win.requestAnimationFrame === "function" ? this.win.requestAnimationFrame.bind(this.win) : (cb) => setTimeout(cb, 16);
      raf(() => {
        this._rafScheduled = false;
        for (const [id, overlay] of Array.from(this.overlays)) {
          overlay.updatePosition();
          if (overlay.isDestroyed) this.overlays.delete(id);
        }
      });
    }
  }

  PyIDM.OverlayManager = OverlayManager;
  if (typeof module !== "undefined" && module.exports) module.exports = { OverlayManager };
})(typeof globalThis !== "undefined" ? globalThis : window);
