/**
 * FrameExtractor — frame-aware discovery.
 *
 *  1. Identity: asks the background who we are (frameId, parentFrameId, tab title/url) and publishes
 *     it as the coordinator's frame context (stamps candidates, iframe filename titles, page_url).
 *  2. Upward relay: a frame that has network/manifest media but NO player of its own (a hidden
 *     loader iframe, a worker-driven frame) forwards those unassigned candidates to its parent frame
 *     via the background, after a grace period.
 *  3. Receiving: candidates relayed from child frames are emitted here (unassigned) so the parent's
 *     association rules decide which of its players — if any — they belong to.
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});
  const C = PyIDM.contracts;

  const ORPHAN_GRACE_MS = 4000;
  const RELAY_DEBOUNCE_MS = 800;
  const MAX_RELAY = 40;
  const RELAY_FIELDS = [
    "url", "mimeType", "width", "height", "bitrate", "resourceType", "discoveryMethod", "mediaType", "codecs",
    "container", "sizeBytes", "sizeIsEstimate", "frameRate", "durationSec", "isLive", "isDrm", "title",
    "qualityHint", "variantId", "parentKey", "supersedes", "companionAudioUrl", "variant", "verified", "observedAt", "frameId",
  ];

  class FrameExtractor extends C.BaseExtractor {
    constructor() {
      super("frame");
      this._startedAt = 0;
      this._relayTimer = null;
      this._lastRelaySignature = "";
    }

    start(ctx) {
      super.start(ctx);
      this._startedAt = ctx.now();
      const channel = ctx.services.channel;
      if (!channel) return;

      this.own(
        channel.onMessage((message) => {
          if (message.action === "FRAME_RELAY" && Array.isArray(message.candidates)) {
            this._receive(message.fromFrameId, message.candidates);
          } else if (message.action === "TAB_CONTEXT_UPDATED") {
            this.ctx && this.ctx.setFrameContext({ tabTitle: message.tabTitle, tabUrl: message.tabUrl });
          }
        })
      );
      this.own(ctx.on("candidates-changed", () => this._scheduleRelay()));
      this.own(() => clearTimeout(this._relayTimer));
      // Re-check orphan status after the grace period even if nothing else changes.
      const t = setTimeout(() => this._scheduleRelay(), ORPHAN_GRACE_MS + 50);
      this.own(() => clearTimeout(t));
      return this._hello();
    }

    scan() {
      return this._hello();
    }

    async _hello() {
      if (!this.ctx) return;
      const r = await this.ctx.services.channel.send({ action: "FRAME_HELLO", url: this.ctx.window.location.href }, 4000);
      if (!this.ctx || !r.ok || !r.response) return;
      const { frameId, parentFrameId, tabTitle, tabUrl } = r.response;
      this.ctx.setFrameContext({
        frameId: Number.isInteger(frameId) ? frameId : -1,
        parentFrameId: Number.isInteger(parentFrameId) ? parentFrameId : -1,
        isTop: frameId === 0,
        tabTitle: typeof tabTitle === "string" ? tabTitle : "",
        tabUrl: typeof tabUrl === "string" ? tabUrl : "",
      });
    }

    _receive(fromFrameId, rawCandidates) {
      if (!this.ctx) return;
      const scope = `frame:${Number.isInteger(fromFrameId) ? fromFrameId : "?"}`;
      const list = rawCandidates.slice(0, MAX_RELAY).map((raw) => {
        const c = {};
        for (const f of RELAY_FIELDS) if (raw && raw[f] !== undefined) c[f] = raw[f];
        c.source = scope;
        c.playerId = C.UNASSIGNED_PLAYER;
        return c;
      });
      this.ctx.replace(scope, list);
    }

    _scheduleRelay() {
      if (!this.ctx || this._relayTimer) return;
      this._relayTimer = setTimeout(() => {
        this._relayTimer = null;
        this._relayIfOrphan();
      }, RELAY_DEBOUNCE_MS);
    }

    _relayIfOrphan() {
      const ctx = this.ctx;
      if (!ctx) return;
      const frame = ctx.frame;
      if (frame.isTop || frame.frameId <= 0) return;
      if (ctx.now() - this._startedAt < ORPHAN_GRACE_MS) return;
      if (ctx.registry.list().length > 0) return; // this frame has its own players

      const orphans = ctx
        .candidates((c) => c.playerId === C.UNASSIGNED_PLAYER && (c.discoveryMethod === "network" || c.discoveryMethod === "manifest"))
        .slice(0, MAX_RELAY)
        .map((c) => {
          const out = {};
          for (const f of RELAY_FIELDS) out[f] = c[f];
          return out;
        });
      const signature = orphans.map((o) => `${o.url}|${o.variantId || ""}`).sort().join("\n");
      if (!orphans.length || signature === this._lastRelaySignature) return;
      this._lastRelaySignature = signature;
      ctx.services.channel.send({ action: "RELAY_TO_PARENT", candidates: orphans }, 4000);
    }
  }

  PyIDM.FrameExtractor = FrameExtractor;
  if (typeof module !== "undefined" && module.exports) module.exports = { FrameExtractor };
})(typeof globalThis !== "undefined" ? globalThis : window);
