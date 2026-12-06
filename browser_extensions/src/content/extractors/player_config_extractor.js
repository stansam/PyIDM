/**
 * PlayerConfigExtractor — media exposed by JavaScript player configurations.
 *
 * MV3 content scripts live in an isolated world and cannot read page globals, so this extractor
 * combines two safe channels:
 *   1. Static, page-declared metadata readable from the DOM: JSON-LD VideoObject/AudioObject
 *      (contentUrl only — embedUrl is a web page, never a download) and og:video / og:audio with a
 *      media MIME type.
 *   2. The MAIN-world bridge (page/main_world_bridge.js): hls.js / dash.js / Shaka source hooks that
 *      bind a manifest to its exact <video> element, plus on-demand probes of video.js / JW Player
 *      playlists. It also reports SPA navigations (history.pushState/replaceState).
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});
  const C = PyIDM.contracts;
  const U = PyIDM.utils;

  const MAX_JSONLD_CHARS = 512 * 1024;
  const MEDIA_LD_TYPES = /^(VideoObject|AudioObject|MediaObject|Clip|Movie|Episode)$/i;

  class PlayerConfigExtractor extends C.BaseExtractor {
    constructor() {
      super("player-config");
    }

    start(ctx) {
      super.start(ctx);
      const bridge = ctx.services.bridge;
      if (bridge) {
        this.own(bridge.on("player-source", (msg) => this._onPlayerSource(msg)));
        this.own(bridge.on("navigate", (msg) => ctx.notifyNavigation(typeof msg.url === "string" ? msg.url : "")));
      }
      this.own(
        ctx.on("navigate", () => {
          if (!this.ctx) return;
          this.ctx.retract("jsonld");
          this.ctx.retract("og");
          this.ctx.retract("probe");
          // Give the SPA a moment to render the new page's metadata.
          const t = setTimeout(() => this.scan("navigate"), 1200);
          this.own(() => clearTimeout(t));
        })
      );
      this.own(ctx.on("player-added", () => this._probeLibraries()));

      const doc = ctx.document;
      if (doc.readyState === "loading") {
        const onReady = () => this.scan("dom-ready");
        doc.addEventListener("DOMContentLoaded", onReady, { once: true });
        this.own(() => doc.removeEventListener("DOMContentLoaded", onReady));
      } else {
        this.scan("start");
      }
    }

    scan() {
      if (!this.ctx) return;
      this._readJsonLd();
      this._readOpenGraph();
      return this._probeLibraries();
    }

    // -------------------------------------------------------------- static metadata

    _readJsonLd() {
      const doc = this.ctx.document;
      const out = [];
      for (const script of doc.querySelectorAll('script[type="application/ld+json"]')) {
        const text = script.textContent || "";
        if (!text || text.length > MAX_JSONLD_CHARS) continue;
        let data;
        try {
          data = JSON.parse(text);
        } catch (_err) {
          continue;
        }
        this._walkLd(data, out, 0);
      }
      this.ctx.replace("jsonld", out);
    }

    _walkLd(node, out, depth) {
      if (!node || depth > 6 || out.length >= 20) return;
      if (Array.isArray(node)) {
        for (const n of node) this._walkLd(n, out, depth + 1);
        return;
      }
      if (typeof node !== "object") return;
      const types = [].concat(node["@type"] || []);
      if (types.some((t) => MEDIA_LD_TYPES.test(String(t))) && typeof node.contentUrl === "string") {
        const mime = typeof node.encodingFormat === "string" && node.encodingFormat.includes("/") ? node.encodingFormat : null;
        const isAudio = types.some((t) => /AudioObject/i.test(String(t))) || (mime && mime.startsWith("audio/"));
        out.push({
          source: "json-ld",
          playerId: C.UNASSIGNED_PLAYER,
          url: node.contentUrl,
          mimeType: mime,
          width: parseLdDimension(node.width),
          height: parseLdDimension(node.height),
          bitrate: parseLdBitrate(node.bitrate),
          resourceType: isAudio ? "audio" : undefined,
          title: typeof node.name === "string" ? node.name : null,
          discoveryMethod: "player-config",
          verified: false,
        });
      }
      for (const key of ["@graph", "video", "audio", "associatedMedia", "subjectOf", "hasPart", "mainEntity"]) {
        if (node[key]) this._walkLd(node[key], out, depth + 1);
      }
    }

    _readOpenGraph() {
      const doc = this.ctx.document;
      const meta = (prop) => {
        const el = doc.querySelector(`meta[property='${prop}'], meta[name='${prop}']`);
        return el ? el.getAttribute("content") : null;
      };
      const out = [];
      for (const kind of ["video", "audio"]) {
        const url = meta(`og:${kind}:secure_url`) || meta(`og:${kind}:url`) || meta(`og:${kind}`);
        const type = meta(`og:${kind}:type`);
        if (!url) continue;
        // og:video frequently points at an embeddable HTML player page — only accept real media.
        const ext = U.urlExtension(U.canonicalUrl(url, doc.baseURI) || "");
        const mediaByType = type && U.isMediaMime(type);
        const mediaByExt = U.VIDEO_EXTENSIONS.has(ext) || U.AUDIO_EXTENSIONS.has(ext) || U.MANIFEST_EXTENSIONS.has(ext);
        if (!mediaByType && !(mediaByExt && !type)) continue;
        out.push({
          source: "open-graph",
          playerId: C.UNASSIGNED_PLAYER,
          url,
          mimeType: type,
          width: kind === "video" ? meta("og:video:width") : null,
          height: kind === "video" ? meta("og:video:height") : null,
          resourceType: kind === "audio" ? "audio" : undefined,
          discoveryMethod: "player-config",
          verified: false,
        });
      }
      this.ctx.replace("og", out);
    }

    // -------------------------------------------------------------- MAIN-world bridge

    _playerForRef(ref) {
      return ref ? this.ctx.registry.findByRef(ref) : null;
    }

    _onPlayerSource(msg) {
      if (!this.ctx || typeof msg.url !== "string") return;
      const player = this._playerForRef(msg.ref);
      const scope = `bridge:${msg.ref || msg.url}`;
      this.ctx.replace(scope, [
        {
          source: U.sanitizeText(msg.lib || "page-player", 24),
          playerId: player ? player.id : C.UNASSIGNED_PLAYER,
          url: msg.url,
          mimeType: typeof msg.mimeType === "string" ? msg.mimeType : null,
          discoveryMethod: "player-config",
          // A player library was told to load this URL into a media element.
          verified: Boolean(msg.mimeType && U.isMediaMime(msg.mimeType)) || /\.(m3u8|mpd)(\?|$)/i.test(msg.url),
          observedAt: this.ctx.now(),
        },
      ]);
    }

    async _probeLibraries() {
      const bridge = this.ctx && this.ctx.services.bridge;
      if (!bridge) return;
      const data = await bridge.request("players");
      if (!this.ctx || !data || !Array.isArray(data.players)) return;
      const out = [];
      for (const p of data.players.slice(0, 10)) {
        const player = this._playerForRef(p.ref);
        for (const s of [].concat(p.sources || []).slice(0, 20)) {
          if (!s || typeof s.url !== "string") continue;
          out.push({
            source: U.sanitizeText(p.lib || "page-player", 24),
            playerId: player ? player.id : C.UNASSIGNED_PLAYER,
            url: s.url,
            mimeType: typeof s.type === "string" ? s.type : null,
            width: s.width,
            height: s.height,
            bitrate: s.bitrate,
            qualityHint: typeof s.label === "string" ? s.label : null,
            title: typeof p.title === "string" ? p.title : null,
            discoveryMethod: "player-config",
            verified: false,
          });
        }
      }
      this.ctx.replace("probe", out);
    }
  }

  function parseLdDimension(v) {
    if (typeof v === "number") return v;
    if (typeof v === "string") return parseInt(v, 10) || null;
    if (v && typeof v === "object" && v.value !== undefined) return parseInt(v.value, 10) || null;
    return null;
  }

  function parseLdBitrate(v) {
    if (typeof v === "number") return v;
    if (typeof v !== "string") return null;
    const m = /([\d.]+)\s*(k|m)?/i.exec(v);
    if (!m) return null;
    const n = parseFloat(m[1]);
    const unit = (m[2] || "").toLowerCase();
    return Math.round(unit === "m" ? n * 1e6 : unit === "k" ? n * 1e3 : n);
  }

  PyIDM.PlayerConfigExtractor = PlayerConfigExtractor;
  if (typeof module !== "undefined" && module.exports) module.exports = { PlayerConfigExtractor };
})(typeof globalThis !== "undefined" ? globalThis : window);
