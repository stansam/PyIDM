/**
 * YouTube site adapter.
 *
 * Source of truth: the player response (videoDetails + streamingData), read through the MAIN-world
 * bridge (movie_player.getPlayerResponse(), which stays current across SPA navigation) with a
 * fallback to the inline ytInitialPlayerResponse script (first page load only).
 *
 * Guarantees:
 *  - The response is used only if videoDetails.videoId matches the URL's current video (stale SPA
 *    data and pre-roll ad responses are ignored).
 *  - Only formats with a direct `url` are offered. Formats protected by signatureCipher are skipped
 *    rather than guessed — no unverified URLs.
 *  - Adaptive (DASH) video-only formats carry the best matching audio format as companion audio.
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});
  const U = PyIDM.utils;

  const HOST_RE = /(^|\.)(youtube\.com|youtube-nocookie\.com)$/i;
  const MAX_INLINE_SCRIPT = 3 * 1024 * 1024;

  function currentVideoId(loc) {
    if (!loc) return null;
    const v = loc.searchParams && loc.searchParams.get("v");
    if (v) return v;
    const m = /^\/(?:shorts|embed|live|v)\/([A-Za-z0-9_-]{6,})/.exec(loc.pathname || "");
    return m ? m[1] : null;
  }

  const extractJsonObject = U.extractJsonObject;

  function readInlinePlayerResponse(doc) {
    for (const script of doc.querySelectorAll("script:not([src])")) {
      const text = script.textContent || "";
      if (text.length > MAX_INLINE_SCRIPT) continue;
      const idx = text.indexOf("ytInitialPlayerResponse");
      if (idx < 0) continue;
      const eq = text.indexOf("=", idx);
      if (eq < 0) continue;
      const obj = extractJsonObject(text, eq);
      if (obj && obj.videoDetails) return obj;
    }
    return null;
  }

  function containerFamily(mime) {
    const m = U.normalizeMime(mime);
    if (m.endsWith("/webm")) return "webm";
    if (m.endsWith("/mp4")) return "mp4";
    return m;
  }

  const youtubeAdapter = {
    id: "youtube",
    _titleById: new Map(),
    _listeners: [],

    matches(loc) {
      return HOST_RE.test(loc.hostname) && Boolean(currentVideoId(loc));
    },

    start(actx) {
      const doc = actx.document;
      for (const type of ["yt-navigate-finish", "yt-page-data-updated", "yt-player-updated"]) {
        const handler = () => actx.refresh();
        doc.addEventListener(type, handler);
        this._listeners.push(() => doc.removeEventListener(type, handler));
      }
    },

    stop() {
      for (const off of this._listeners.splice(0)) off();
    },

    getTitle(_element) {
      let loc = null;
      try {
        loc = new URL(root.location.href);
      } catch (_err) {
        loc = null;
      }
      const id = currentVideoId(loc);
      return (id && this._titleById.get(id)) || null;
    },

    _findPlayer(registry) {
      for (const p of registry.list()) {
        const el = p.element;
        if (p.kind === "video" && el.closest && el.closest("#movie_player, .html5-video-player")) return p;
      }
      return null;
    },

    async extract(actx) {
      const loc = new URL(actx.window.location.href);
      const videoId = currentVideoId(loc);
      if (!videoId) return [];

      let response = null;
      if (actx.bridge) {
        const data = await actx.bridge.request("youtube", { videoId }, 5000);
        if (data && data.playerResponse && typeof data.playerResponse === "object") response = data.playerResponse;
      }
      if (!response || !response.videoDetails || response.videoDetails.videoId !== videoId) {
        const inline = readInlinePlayerResponse(actx.document);
        if (inline && inline.videoDetails && inline.videoDetails.videoId === videoId) response = inline;
      }
      if (!response || !response.videoDetails || response.videoDetails.videoId !== videoId) {
        return [{
          playerId: "*",
          url: loc.href,
          mediaType: "YOUTUBE",
          resourceType: "combined",
          container: "mp4",
          qualityHint: "Best Available",
          title: null,
          isLive: false,
          isDrm: false,
          verified: true,
          variant: { kind: "youtube-page", video_id: videoId },
        }];
      }

      const details = response.videoDetails;
      const title = U.sanitizeText(details.title || "", 200);
      if (title) this._titleById.set(videoId, title);
      if (this._titleById.size > 50) this._titleById.delete(this._titleById.keys().next().value);

      const sd = response.streamingData || {};
      const player = this._findPlayer(actx.registry);
      const playerId = player ? player.id : "*";
      const drmWide = Array.isArray(sd.licenseInfos) && sd.licenseInfos.length > 0;
      const durationSec = details.lengthSeconds ? parseInt(details.lengthSeconds, 10) || null : null;
      const isLive = Boolean(details.isLive || (details.isLiveContent && sd.hlsManifestUrl));
      const out = [];

      const toCandidate = (f, adaptive) => {
        if (!f || typeof f.url !== "string") return null; // signatureCipher-only formats are skipped
        const mime = typeof f.mimeType === "string" ? f.mimeType : "";
        const codecs = U.codecsFromMime(mime);
        const isAudio = U.normalizeMime(mime).startsWith("audio/");
        return {
          playerId,
          url: f.url,
          mediaType: "PROGRESSIVE",
          mimeType: mime,
          codecs,
          width: f.width,
          height: f.height,
          bitrate: f.averageBitrate || f.bitrate,
          frameRate: f.fps,
          sizeBytes: f.contentLength ? parseInt(f.contentLength, 10) : null,
          durationSec: f.approxDurationMs ? parseInt(f.approxDurationMs, 10) / 1000 : durationSec,
          resourceType: isAudio ? "audio" : adaptive ? "video" : "combined",
          qualityHint: f.qualityLabel || null,
          title,
          isDrm: drmWide || Boolean(f.drmFamilies && f.drmFamilies.length),
          verified: true,
          variant: { kind: "youtube-itag", itag: f.itag || null, video_id: videoId },
        };
      };

      for (const f of sd.formats || []) {
        const c = toCandidate(f, false);
        if (c) out.push(c);
      }
      const adaptive = (sd.adaptiveFormats || []).map((f) => toCandidate(f, true)).filter(Boolean);
      const audio = adaptive.filter((c) => c.resourceType === "audio").sort((a, b) => (b.bitrate || 0) - (a.bitrate || 0));
      const FAMILY_AUDIO = { mp4: ["mp4", "m4a"], webm: ["webm", "weba"] };
      for (const c of adaptive) {
        if (c.resourceType === "video") {
          const fam = containerFamily(c.mimeType);
          const allowed = FAMILY_AUDIO[fam] || [fam];
          const match = audio.find((a) => allowed.includes(containerFamily(a.mimeType))) || null;
          if (match) c.companionAudioUrl = match.url;
        }
        out.push(c);
      }

      if (typeof sd.hlsManifestUrl === "string") {
        out.push({
          playerId,
          url: sd.hlsManifestUrl,
          mediaType: "HLS",
          mimeType: "application/x-mpegurl",
          title,
          isLive,
          isDrm: drmWide,
          verified: true,
        });
      }
      if (out.length === 0 && !drmWide) {
        out.push({
          playerId,
          url: loc.href,
          mediaType: "YOUTUBE",
          resourceType: "combined",
          container: "mp4",
          qualityHint: "Best Available",
          title,
          isLive,
          isDrm: false,
          verified: true,
          variant: { kind: "youtube-page", video_id: videoId },
        });
      }
      return out;
    },
  };

  youtubeAdapter._currentVideoId = currentVideoId;

  PyIDM.siteAdapters = PyIDM.siteAdapters || [];
  PyIDM.siteAdapters.push(youtubeAdapter);
  if (typeof module !== "undefined" && module.exports) module.exports = youtubeAdapter;
})(typeof globalThis !== "undefined" ? globalThis : window);
