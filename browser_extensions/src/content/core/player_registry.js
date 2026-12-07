/**
 * PyIDM PlayerRegistry: stable playerId per media element + per-player lifecycle signals.
 *
 * Events:
 *   "added"   (player)
 *   "removed" (player)
 *   "reset"   (player, reason)   — src swap (pre-roll → feature, SPA navigation, new MediaSource)
 *   "changed" (player)           — activity / signal updates that may change status
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});
  const U = PyIDM.utils;
  const M = PyIDM.mediaUtils;

  class PlayerRegistry extends U.Emitter {
    constructor({ window: win, now } = {}) {
      super();
      this.win = win || root;
      this.now = typeof now === "function" ? now : () => Date.now();
      this._byElement = new WeakMap();
      this._byId = new Map();
      this._counter = 0;
    }

    register(el) {
      if (!el || el.nodeType !== 1) return null;
      const existing = this._byElement.get(el);
      if (existing && this._byId.has(existing.id)) return existing;

      const t = this.now();
      const player = {
        id: `p${++this._counter}`,
        element: el,
        kind: el.tagName === "AUDIO" ? "audio" : "video",
        sourceKey: M.getSourceKey(el),
        mediaUrls: M.getMediaElementUrls(el),
        usesBlob: M.isBlobBacked(el),
        epoch: 0,
        createdAt: t,
        loadStartedAt: M.getSourceKey(el) ? t : null,
        lastActivityAt: t,
        resetAt: null,
        startedPlayingAt: el.paused === false ? t : null,
        signals: { drm: false },
      };
      this._byElement.set(el, player);
      this._byId.set(player.id, player);
      this.emit("added", player);
      return player;
    }

    unregister(el) {
      const player = this._byElement.get(el);
      if (!player) return;
      this._byElement.delete(el);
      this._byId.delete(player.id);
      this.emit("removed", player);
    }

    get(id) {
      return this._byId.get(id) || null;
    }

    findByElement(el) {
      const p = el ? this._byElement.get(el) : null;
      return p && this._byId.has(p.id) ? p : null;
    }

    list() {
      return Array.from(this._byId.values());
    }

    /** Player whose own element references this URL (src/currentSrc/<source>) or blob key. */
    findByUrl(url) {
      if (!url) return null;
      for (const p of this._byId.values()) {
        if (p.mediaUrls.has(url) || p.sourceKey === url) return p;
      }
      return null;
    }

    /** Player whose element carries the MAIN-world bridge reference token. */
    findByRef(token) {
      if (!token) return null;
      for (const p of this._byId.values()) {
        if (p.element.getAttribute && p.element.getAttribute("data-pyidm-ref") === token) return p;
      }
      return null;
    }

    /**
     * Re-read element sources. Returns true when the playing source changed and the player was reset.
     */
    refresh(player, reason = "refresh") {
      if (!player) return false;
      const el = player.element;
      const newKey = M.getSourceKey(el);
      player.mediaUrls = M.getMediaElementUrls(el);
      player.usesBlob = M.isBlobBacked(el);
      if (newKey !== player.sourceKey) {
        const hadSource = Boolean(player.sourceKey);
        player.sourceKey = newKey;
        if (newKey) player.loadStartedAt = this.now();
        if (hadSource && newKey) {
          this.reset(player, reason === "refresh" ? "src-change" : reason);
          return true;
        }
        this.emit("changed", player);
      }
      return false;
    }

    reset(player, reason) {
      if (!player) return;
      const t = this.now();
      player.epoch += 1;
      player.resetAt = t;
      player.loadStartedAt = t;
      player.lastActivityAt = t;
      player.startedPlayingAt = player.element.paused === false ? t : null;
      player.signals = { drm: false };
      player.mediaUrls = M.getMediaElementUrls(player.element);
      player.sourceKey = M.getSourceKey(player.element);
      player.usesBlob = M.isBlobBacked(player.element);
      this.emit("reset", player, reason || "reset");
    }

    /** Media event bookkeeping used for temporal stream ↔ player association. */
    noteActivity(el, eventType) {
      const player = this.findByElement(el);
      if (!player) return null;
      const t = this.now();
      if (eventType === "loadstart" || eventType === "emptied") {
        if (this.refresh(player, "src-change")) return player;
        player.loadStartedAt = t;
      }
      if (eventType === "playing" || eventType === "play") {
        if (!player.startedPlayingAt) player.startedPlayingAt = t;
      }
      if (eventType === "loadedmetadata") {
        player.mediaUrls = M.getMediaElementUrls(el);
        player.usesBlob = M.isBlobBacked(el);
      }
      player.lastActivityAt = t;
      this.emit("changed", player);
      return player;
    }

    setSignal(player, key, value) {
      if (!player || player.signals[key] === value) return;
      player.signals[key] = value;
      this.emit("changed", player);
    }

    /** Characteristics used for association (ads / previews never win against a main player). */
    describe(player) {
      const el = player.element;
      let rect = null;
      try {
        rect = el.getBoundingClientRect();
      } catch (_err) {
        rect = null;
      }
      const area = rect ? rect.width * rect.height : 0;
      const visible = rect ? M.isMediaVisible(el, this.win, rect) : false;
      const playing = el.paused === false && !el.ended;
      const preview = M.isLikelyPreviewLoop(el, rect);
      const adLike = M.isAdLikeElement(el);

      // S4B: Centralized eligibility decision.
      // A player is eligible for an overlay ONLY if it is not an ad, not a tiny preview,
      // and meets minimum size/visibility requirements.
      const eligible = !adLike && !preview && visible && area >= 120 * 90;

      return {
        area,
        visible,
        playing,
        preview,
        adLike,
        eligible,
      };
    }

    clear() {
      for (const p of this.list()) this.unregister(p.element);
    }
  }

  PyIDM.PlayerRegistry = PlayerRegistry;
  if (typeof module !== "undefined" && module.exports) module.exports = { PlayerRegistry };
})(typeof globalThis !== "undefined" ? globalThis : window);
