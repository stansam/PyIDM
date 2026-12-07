/**
 * DOMExtractor — discovers <video> and eligible <audio controls> elements (including open shadow
 * roots), registers them as players, tracks their lifecycle events and emits their own non-blob
 * source URLs as candidates. Never touches the overlay.
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});
  const C = PyIDM.contracts;
  const M = PyIDM.mediaUtils;

  const MEDIA_EVENTS = ["loadstart", "loadedmetadata", "play", "playing", "emptied", "encrypted", "resize"];

  class DOMExtractor extends C.BaseExtractor {
    constructor() {
      super("dom");
      this._observedShadowRoots = new WeakSet();
      this._observers = [];
    }

    start(ctx) {
      super.start(ctx);
      const doc = ctx.document;
      const begin = () => {
        if (!this.ctx) return;
        this._scanSubtree(doc.documentElement || doc);
        this._observe(doc.documentElement);
      };
      if (doc.readyState === "loading") {
        const onReady = () => begin();
        doc.addEventListener("DOMContentLoaded", onReady, { once: true });
        this.own(() => doc.removeEventListener("DOMContentLoaded", onReady));
      } else {
        begin();
      }

      // Capture-phase media events reach us even from inside open shadow roots.
      const onMediaEvent = (e) => this._onMediaEvent(e);
      for (const type of MEDIA_EVENTS) {
        doc.addEventListener(type, onMediaEvent, true);
        this.own(() => doc.removeEventListener(type, onMediaEvent, true));
      }

      this.own(ctx.on("player-reset", (player) => this._emitPlayer(player)));
      this.own(() => {
        for (const o of this._observers.splice(0)) o.disconnect();
      });
    }

    scan() {
      if (!this.ctx) return;
      this._scanSubtree(this.ctx.document.documentElement || this.ctx.document);
      for (const player of this.ctx.registry.list()) {
        if (!M.isMediaConnected(player.element, this.ctx.document)) {
          this.ctx.registry.unregister(player.element);
          continue;
        }
        this.ctx.registry.refresh(player);
        this._emitPlayer(player);
      }
    }

    _onMediaEvent(e) {
      const el = e.target;
      if (!el || (el.tagName !== "VIDEO" && el.tagName !== "AUDIO")) return;
      let player = this.ctx.registry.findByElement(el);
      if (!player) {
        if (!M.isEligibleMediaElement(el)) return;
        player = this._register(el);
      }
      if (e.type === "encrypted") {
        this.ctx.registry.setSignal(player, "drm", true);
        return;
      }
      this.ctx.registry.noteActivity(el, e.type);
      if (e.type === "loadstart" || e.type === "loadedmetadata" || e.type === "emptied" || e.type === "resize") {
        this._emitPlayer(player);
      }
    }

    _register(el) {
      const player = this.ctx.registry.register(el);
      if (player) this._emitPlayer(player);
      return player;
    }

    /** Emit the element's own sources. Scope = playerId so removed sources disappear. */
    _emitPlayer(player) {
      if (!this.ctx || !player) return;
      const el = player.element;
      const isAudio = player.kind === "audio";
      const candidates = [];
      const currentSrc = el.currentSrc || el.src || el.getAttribute("src") || "";
      const loaded = typeof el.readyState === "number" && el.readyState >= 1;

      if (currentSrc && !/^(blob:|data:|mediasource:)/i.test(currentSrc)) {
        const matchingSource = Array.from(el.querySelectorAll ? el.querySelectorAll("source") : []).find(
          (s) => (s.src || s.getAttribute("src")) === currentSrc
        );
        candidates.push({
          source: "dom:current",
          playerId: player.id,
          url: currentSrc,
          mimeType: matchingSource ? matchingSource.type || matchingSource.getAttribute("type") : null,
          width: !isAudio && loaded ? el.videoWidth : null,
          height: !isAudio && loaded ? el.videoHeight : null,
          resourceType: isAudio ? "audio" : "combined",
          discoveryMethod: "dom",
          // The browser decoded metadata from this URL: it is real media.
          verified: loaded,
          durationSec: loaded && isFinite(el.duration) ? el.duration : null,
          isLive: loaded && el.duration === Infinity,
        });
      }

      if (typeof el.querySelectorAll === "function") {
        for (const s of el.querySelectorAll("source")) {
          const url = s.src || s.getAttribute("src");
          if (!url || /^(blob:|data:|mediasource:)/i.test(url) || url === currentSrc) continue;
          const type = s.type || s.getAttribute("type") || null;
          const sizeAttr = s.getAttribute("size") || s.getAttribute("res") || s.getAttribute("label") || s.getAttribute("data-quality");
          candidates.push({
            source: "dom:source",
            playerId: player.id,
            url,
            mimeType: type,
            qualityHint: sizeAttr && /^\d{3,4}p?$/i.test(sizeAttr) ? `${parseInt(sizeAttr, 10)}p` : null,
            resourceType: isAudio ? "audio" : undefined,
            discoveryMethod: "dom",
            verified: false,
          });
        }
      }
      this.ctx.replace(player.id, candidates);
    }

    _scanSubtree(rootNode) {
      if (!rootNode || !this.ctx) return;
      if (rootNode.nodeType === 1) {
        if (M.isEligibleMediaElement(rootNode)) this._register(rootNode);
        if (rootNode.shadowRoot) this._attachShadowRoot(rootNode.shadowRoot);
      }
      if (typeof rootNode.querySelectorAll !== "function") return;
      for (const el of rootNode.querySelectorAll("video, audio")) {
        if (M.isEligibleMediaElement(el)) this._register(el);
      }
      for (const el of rootNode.querySelectorAll("*")) {
        if (el.shadowRoot) this._attachShadowRoot(el.shadowRoot);
      }
    }

    _attachShadowRoot(shadowRoot) {
      if (!shadowRoot || this._observedShadowRoots.has(shadowRoot)) return;
      this._observedShadowRoots.add(shadowRoot);
      this._scanSubtree(shadowRoot);
      this._observe(shadowRoot);
    }

    _cleanupSubtree(rootNode) {
      if (!rootNode || (rootNode.nodeType !== 1 && rootNode.nodeType !== 11)) return;
      const registry = this.ctx.registry;
      const drop = (el) => {
        // Elements moved elsewhere in the document stay registered.
        if (registry.findByElement(el) && !M.isMediaConnected(el, this.ctx.document)) registry.unregister(el);
      };
      if (rootNode.nodeType === 1 && (rootNode.tagName === "VIDEO" || rootNode.tagName === "AUDIO")) drop(rootNode);
      if (rootNode.shadowRoot) this._cleanupSubtree(rootNode.shadowRoot);
      if (typeof rootNode.querySelectorAll === "function") {
        for (const el of rootNode.querySelectorAll("video, audio")) drop(el);
        for (const el of rootNode.querySelectorAll("*")) if (el.shadowRoot) this._cleanupSubtree(el.shadowRoot);
      }
    }

    _onMediaChanged(el) {
      const registry = this.ctx.registry;
      const player = registry.findByElement(el);
      if (M.isEligibleMediaElement(el)) {
        if (!player) {
          this._register(el);
        } else {
          registry.refresh(player);
          this._emitPlayer(player);
        }
      } else if (player) {
        registry.unregister(el);
      }
    }

    _observe(rootNode) {
      const Ctor = this.ctx.window.MutationObserver || root.MutationObserver;
      if (!rootNode || !Ctor) return;
      const observer = new Ctor((mutations) => {
        if (!this.ctx) return;
        for (const m of mutations) {
          if (m.type === "childList") {
            for (const node of m.addedNodes) {
              if (!node || node.nodeType !== 1) continue;
              // S10A: Scoped scanning - only scan for media in the added subtree.
              if (node.tagName === "SOURCE" && m.target && m.target.nodeType === 1) this._onMediaChanged(m.target);
              else if (node.tagName === "VIDEO" || node.tagName === "AUDIO") this._onMediaChanged(node);
              else if (node.querySelectorAll) this._scanSubtree(node);
            }
            for (const node of m.removedNodes) {
              if (!node || node.nodeType !== 1) continue;
              if (node.tagName === "SOURCE" && m.target && m.target.nodeType === 1) this._onMediaChanged(m.target);
              else if (node.tagName === "VIDEO" || node.tagName === "AUDIO") {
                if (!M.isMediaConnected(node, this.ctx.document)) this.ctx.registry.unregister(node);
              }
              else if (node.querySelectorAll) this._cleanupSubtree(node);
            }
          } else if (m.type === "attributes") {
            const target = m.target;
            if (!target || target.nodeType !== 1) continue;
            if (target.tagName === "VIDEO" || target.tagName === "AUDIO") this._onMediaChanged(target);
            else if (target.tagName === "SOURCE" && target.parentElement) this._onMediaChanged(target.parentElement);
          }
        }
      });
      observer.observe(rootNode, { childList: true, subtree: true, attributes: true, attributeFilter: ["src", "controls", "type"] });
      this._observers.push(observer);
    }
  }

  PyIDM.DOMExtractor = DOMExtractor;
  if (typeof module !== "undefined" && module.exports) module.exports = { DOMExtractor };
})(typeof globalThis !== "undefined" ? globalThis : window);
