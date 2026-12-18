/**
 * NetworkExtractor — turns frame-scoped webRequest observations (made by background/sniffer.js)
 * into candidates. The background only ever returns/pushes observations for THIS frame
 * (sender.frameId), so media requested by an ad iframe never reaches the main frame's players.
 *
 * Candidates are emitted unassigned ("*"): the coordinator associates them by exact element URL
 * match first, then by timing against player load events.
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});
  const C = PyIDM.contracts;
  const U = PyIDM.utils;

  const MAX_OBSERVATIONS = 60;

  class NetworkExtractor extends C.BaseExtractor {
    constructor() {
      super("network");
      this._cache = new Map(); // url -> observation
    }

    start(ctx) {
      super.start(ctx);
      const channel = ctx.services.channel;
      if (!channel) return;

      this.own(
        channel.onMessage((message) => {
          if (message.action === "MEDIA_OBSERVED" && message.observation) {
            this._ingest([message.observation]);
          } else if (message.action === "FRAME_MEDIA_CLEARED") {
            this._cache.clear();
            this.ctx && this.ctx.retract("default");
          }
        })
      );
      this.own(
        ctx.on("navigate", () => {
          // SPA navigation: everything seen so far belongs to the previous "page".
          this._cache.clear();
          if (this.ctx) this.ctx.retract("default");
        })
      );
      return this._query();
    }

    scan() {
      return this._query();
    }

    async _query() {
      if (!this.ctx) return;
      const result = await this.ctx.services.channel.send({ action: "QUERY_FRAME_MEDIA" }, 4000);
      if (!this.ctx || !result.ok || !result.response) return;
      const { observations } = result.response;
      if (Array.isArray(observations)) this._ingest(observations.slice(-MAX_OBSERVATIONS));
    }

    _ingest(observations) {
      if (!this.ctx) return;
      for (const o of observations) {
        if (!o || typeof o.url !== "string") continue;
        this._cache.set(o.url, o);
      }
      const candidates = [];
      for (const o of this._cache.values()) {
        const mime = U.normalizeMime(o.mimeType || "");
        const isManifest = o.kind === "manifest";
        candidates.push({
          source: "network",
          playerId: C.UNASSIGNED_PLAYER,
          frameId: Number.isInteger(o.frameId) ? o.frameId : -1,
          url: o.url,
          mimeType: mime || null,
          mediaType: isManifest ? o.mediaType : "PROGRESSIVE",
          resourceType: mime.startsWith("audio/") ? "audio" : undefined,
          sizeBytes: isManifest ? null : o.sizeBytes,
          discoveryMethod: "network",
          // S5A: Verified only if the background saw real headers or it's a known manifest.
          verified: Boolean(o.verified || isManifest || (mime && U.isMediaMime(mime))),
          observedAt: typeof o.observedAt === "number" ? o.observedAt : this.ctx.now(),
        });
      }
      // S5A: Switch to replace-per-frame to avoid stale accumulation.
      this.ctx.replace("default", candidates);
    }
  }

  PyIDM.NetworkExtractor = NetworkExtractor;
  if (typeof module !== "undefined" && module.exports) module.exports = { NetworkExtractor };
})(typeof globalThis !== "undefined" ? globalThis : window);
