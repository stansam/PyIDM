/**
 * Vimeo site adapter (vimeo.com pages and player.vimeo.com embeds).
 *
 * Reads the player config (window.playerConfig in the embed, or the clip config on vimeo.com)
 * through the MAIN-world bridge, falling back to the inline `playerConfig = {...}` script.
 * Offers progressive renditions (direct MP4 files with exact width/height/fps) and the default-CDN
 * HLS master (expanded into renditions by the ManifestExtractor).
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});
  const U = PyIDM.utils;

  const HOST_RE = /(^|\.)vimeo\.com$/i;
  const MAX_INLINE_SCRIPT = 2 * 1024 * 1024;

  const extractJsonObject = U.extractJsonObject;

  function readInlineConfig(doc) {
    for (const script of doc.querySelectorAll("script:not([src])")) {
      const text = script.textContent || "";
      if (text.length > MAX_INLINE_SCRIPT) continue;
      const idx = text.indexOf("playerConfig");
      if (idx < 0) continue;
      const eq = text.indexOf("=", idx);
      const obj = eq >= 0 ? extractJsonObject(text, eq) : null;
      if (obj && obj.request && obj.request.files) return obj;
    }
    return null;
  }

  const vimeoAdapter = {
    id: "vimeo",
    _title: null,

    matches(loc) {
      if (!HOST_RE.test(loc.hostname)) return false;
      if (/^player\./i.test(loc.hostname)) return /^\/video\/\d+/.test(loc.pathname);
      return /^\/(\d+|channels\/[^/]+\/\d+|groups\/[^/]+\/videos\/\d+|showcase\/\d+\/video\/\d+)/.test(loc.pathname);
    },

    getTitle() {
      return this._title;
    },

    _findPlayer(registry) {
      const players = registry.list().filter((p) => p.kind === "video");
      const inPlayer = players.find((p) => p.element.closest && p.element.closest(".vp-video-wrapper, .vp-video, [data-player]"));
      return inPlayer || null;
    },

    async extract(actx) {
      let config = null;
      if (actx.bridge) {
        const data = await actx.bridge.request("vimeo", {}, 2000);
        if (data && data.config && typeof data.config === "object") config = data.config;
      }
      if (!config) config = readInlineConfig(actx.document);
      if (!config || !config.request || !config.request.files) return [];

      // S10A: Verify config identity against current location to prevent stale metadata.
      const loc = actx.window.location;
      const lastSeg = (loc.pathname || "").split("/").filter(Boolean).pop() || "";
      const clipId = /^\d+$/.test(lastSeg) ? lastSeg : null;
      if (clipId && config.video && String(config.video.id) !== clipId) return [];

      const video = config.video || {};
      const title = U.sanitizeText(video.title || "", 200) || null;
      this._title = title;
      const durationSec = typeof video.duration === "number" ? video.duration : null;
      const player = this._findPlayer(actx.registry);
      const playerId = player ? player.id : "*";
      const files = config.request.files;
      const isDrm = Boolean(config.request.drm || (files.dash && files.dash.drm) || (files.hls && files.hls.drm));
      const out = [];

      for (const p of Array.isArray(files.progressive) ? files.progressive : []) {
        if (!p || typeof p.url !== "string") continue;
        out.push({
          playerId,
          url: p.url,
          mediaType: "PROGRESSIVE",
          mimeType: p.mime || "video/mp4",
          width: p.width,
          height: p.height,
          frameRate: p.fps,
          qualityHint: p.quality || null,
          resourceType: "combined",
          durationSec,
          title,
          isDrm,
          verified: true,
          variant: { kind: "vimeo-progressive", profile: p.profile || null },
        });
      }

      const hls = files.hls;
      if (hls && hls.cdns) {
        const cdn = hls.cdns[hls.default_cdn] || Object.values(hls.cdns)[0];
        const url = cdn && (cdn.avc_url || cdn.url);
        if (typeof url === "string") {
          out.push({
            playerId,
            url,
            mediaType: "HLS",
            mimeType: "application/x-mpegurl",
            durationSec,
            title,
            isDrm,
            isLive: Boolean(video.live_event),
            verified: true,
          });
        }
      }
      return out;
    },
  };

  PyIDM.siteAdapters = PyIDM.siteAdapters || [];
  PyIDM.siteAdapters.push(vimeoAdapter);
  if (typeof module !== "undefined" && module.exports) module.exports = vimeoAdapter;
})(typeof globalThis !== "undefined" ? globalThis : window);
