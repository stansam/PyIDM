/**
 * PyIDM shared utilities (isolated content-script world).
 * URL safety, text sanitisation, media-format helpers and a tiny event emitter.
 * Pure functions only — no DOM mutation, no extension APIs.
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});

  const UNSAFE_CONTROL_RE = /[\x00-\x1f\x7f]/g;
  const FILENAME_UNSAFE_RE = /[\\/*?:"<>|\x00-\x1f\x7f]/g;
  const BLOCKED_SCHEMES = ["blob:", "data:", "javascript:", "about:", "mediasource:", "filesystem:", "chrome:", "moz-extension:", "chrome-extension:"];

  // Known advertising / tracking media hosts and paths. Network media from these never
  // gets attached to a player by heuristic association (explicit DOM ownership still wins).
  const AD_URL_RE = /(^|[./])(doubleclick\.net|googlesyndication\.com|googleadservices\.com|imasdk\.googleapis\.com|adservice\.google\.|moatads\.com|adsrvr\.org|adnxs\.com|springserve\.com|spotxchange\.com|teads\.tv|innovid\.com|serving-sys\.com|2mdn\.net|flashtalking\.com|adform\.net|pubmatic\.com|freewheel\.tv|fwmrm\.net)\b|[/_.-](vast|vpaid|preroll|midroll|adserver|ad[-_]?creative)s?[/_.?-]/i;

  const VIDEO_EXTENSIONS = new Set(["mp4", "webm", "mkv", "mov", "m4v", "avi", "flv", "3gp", "ogv"]);
  const AUDIO_EXTENSIONS = new Set(["mp3", "m4a", "aac", "ogg", "oga", "opus", "wav", "flac", "weba"]);
  const MANIFEST_EXTENSIONS = new Set(["m3u8", "mpd"]);

  const MIME_TO_CONTAINER = Object.freeze({
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/x-matroska": "mkv",
    "video/quicktime": "mov",
    "video/x-m4v": "m4v",
    "video/x-msvideo": "avi",
    "video/x-flv": "flv",
    "video/3gpp": "3gp",
    "video/ogg": "ogv",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/aac": "aac",
    "audio/ogg": "ogg",
    "audio/opus": "opus",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
    "audio/webm": "weba",
  });

  const HLS_MIMES = new Set(["application/vnd.apple.mpegurl", "application/x-mpegurl", "audio/mpegurl", "audio/x-mpegurl"]);
  const DASH_MIMES = new Set(["application/dash+xml"]);

  const VIDEO_CODEC_RE = /^(avc1|avc3|hvc1|hev1|dvh1|dvhe|vp08|vp8|vp09|vp9|av01|mp4v|theora)/i;
  const AUDIO_CODEC_RE = /^(mp4a|ac-3|ec-3|ac-4|opus|vorbis|flac|mp3|alac|dtsc|dtse|dtsx)/i;

  function sanitizeText(value, maxLen = 120) {
    if (value === null || value === undefined) return "";
    return String(value).replace(UNSAFE_CONTROL_RE, " ").replace(/\s+/g, " ").trim().slice(0, maxLen);
  }

  function sanitizeFilenameStem(value, maxLen = 120) {
    if (!value) return "";
    return String(value)
      .replace(FILENAME_UNSAFE_RE, " ")
      .replace(/\s+/g, " ")
      .replace(/^[\s.]+|[\s.]+$/g, "")
      .slice(0, maxLen)
      .trim();
  }

  function isHttpUrl(rawUrl, baseHref) {
    if (!rawUrl || typeof rawUrl !== "string") return false;
    const trimmed = rawUrl.trim();
    if (!trimmed) return false;
    const lower = trimmed.toLowerCase();
    for (const scheme of BLOCKED_SCHEMES) {
      if (lower.startsWith(scheme)) return false;
    }
    try {
      const parsed = baseHref ? new URL(trimmed, baseHref) : new URL(trimmed);
      return parsed.protocol === "http:" || parsed.protocol === "https:";
    } catch (_err) {
      return false;
    }
  }

  /** Absolute href without fragment, or null when not a downloadable http(s) URL. */
  function canonicalUrl(rawUrl, baseHref) {
    if (!isHttpUrl(rawUrl, baseHref)) return null;
    try {
      const parsed = baseHref ? new URL(rawUrl.trim(), baseHref) : new URL(rawUrl.trim());
      parsed.hash = "";
      return parsed.href;
    } catch (_err) {
      return null;
    }
  }

  function urlExtension(rawUrl) {
    if (!rawUrl || typeof rawUrl !== "string") return "";
    try {
      const parsed = new URL(rawUrl);
      const last = parsed.pathname.split("/").filter(Boolean).pop() || "";
      const dot = last.lastIndexOf(".");
      if (dot > 0 && dot < last.length - 1) return last.slice(dot + 1).toLowerCase();
    } catch (_err) {
      // fall through
    }
    return "";
  }

  function normalizeMime(mimeType) {
    if (!mimeType || typeof mimeType !== "string") return "";
    return mimeType.split(";")[0].trim().toLowerCase();
  }

  /** Extract codecs="..." from a full MIME string such as video/mp4; codecs="avc1.64001F, mp4a.40.2". */
  function codecsFromMime(mimeType) {
    if (!mimeType || typeof mimeType !== "string") return null;
    const m = /codecs\s*=\s*"?([^";]+)"?/i.exec(mimeType);
    return m ? m[1].trim() : null;
  }

  function splitCodecs(codecs) {
    if (!codecs || typeof codecs !== "string") return [];
    return codecs.split(",").map((c) => c.trim()).filter(Boolean);
  }

  function classifyCodecs(codecs) {
    const list = splitCodecs(codecs);
    return {
      hasVideo: list.some((c) => VIDEO_CODEC_RE.test(c)),
      hasAudio: list.some((c) => AUDIO_CODEC_RE.test(c)),
      known: list.length > 0,
    };
  }

  function friendlyCodec(codec) {
    if (!codec) return "";
    const c = codec.toLowerCase();
    if (c.startsWith("avc")) return "H.264";
    if (c.startsWith("hvc") || c.startsWith("hev")) return "H.265";
    if (c.startsWith("dvh")) return "Dolby Vision";
    if (c.startsWith("vp09") || c === "vp9") return "VP9";
    if (c.startsWith("vp08") || c === "vp8") return "VP8";
    if (c.startsWith("av01")) return "AV1";
    if (c.startsWith("mp4a.40.5") || c.startsWith("mp4a.40.29")) return "HE-AAC";
    if (c.startsWith("mp4a")) return "AAC";
    if (c === "ac-3") return "AC-3";
    if (c === "ec-3") return "E-AC-3";
    if (c === "opus") return "Opus";
    if (c === "vorbis") return "Vorbis";
    if (c === "flac") return "FLAC";
    return sanitizeText(codec, 16);
  }

  function inferMediaTypeFromUrlOrMime(url, mimeType) {
    const mime = normalizeMime(mimeType);
    if (HLS_MIMES.has(mime)) return "HLS";
    if (DASH_MIMES.has(mime)) return "DASH";
    const ext = urlExtension(url);
    if (ext === "m3u8") return "HLS";
    if (ext === "mpd") return "DASH";
    return "PROGRESSIVE";
  }

  function isMediaMime(mimeType) {
    const mime = normalizeMime(mimeType);
    return mime.startsWith("video/") || mime.startsWith("audio/") || HLS_MIMES.has(mime) || DASH_MIMES.has(mime);
  }

  function formatBytes(bytes) {
    if (typeof bytes !== "number" || !isFinite(bytes) || bytes <= 0) return "";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let val = bytes;
    let idx = 0;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx++;
    }
    const decimals = val < 10 && idx > 0 ? 2 : 1;
    return `${val.toFixed(decimals)} ${units[idx]}`;
  }

  function formatBitrate(bps) {
    if (typeof bps !== "number" || !isFinite(bps) || bps <= 0) return "";
    if (bps >= 1000000) return `${(bps / 1000000).toFixed(1)} Mbps`;
    return `${Math.round(bps / 1000)} kbps`;
  }

  function toPositiveInt(value) {
    const n = typeof value === "number" ? value : parseInt(value, 10);
    return Number.isFinite(n) && n > 0 ? Math.round(n) : null;
  }

  function toPositiveNumber(value) {
    const n = typeof value === "number" ? value : parseFloat(value);
    return Number.isFinite(n) && n > 0 ? n : null;
  }

  /**
   * Extract and parse a balanced JSON object starting at the first "{" at/after `from`
   * (used to read `var config = {...};` from inline scripts without eval).
   */
  function extractJsonObject(text, from = 0) {
    if (typeof text !== "string") return null;
    const start = text.indexOf("{", from);
    if (start < 0) return null;
    let depth = 0;
    let inString = false;
    let escaped = false;
    for (let i = start; i < text.length; i++) {
      const ch = text[i];
      if (inString) {
        if (escaped) escaped = false;
        else if (ch === "\\") escaped = true;
        else if (ch === '"') inString = false;
        continue;
      }
      if (ch === '"') inString = true;
      else if (ch === "{") depth++;
      else if (ch === "}") {
        depth--;
        if (depth === 0) {
          try {
            return JSON.parse(text.slice(start, i + 1));
          } catch (_err) {
            return null;
          }
        }
      }
    }
    return null;
  }

  class Emitter {
    constructor() {
      this._handlers = new Map();
    }
    on(event, handler) {
      if (typeof handler !== "function") return () => {};
      if (!this._handlers.has(event)) this._handlers.set(event, new Set());
      this._handlers.get(event).add(handler);
      return () => this.off(event, handler);
    }
    off(event, handler) {
      const set = this._handlers.get(event);
      if (set) set.delete(handler);
    }
    emit(event, ...args) {
      const set = this._handlers.get(event);
      if (!set) return;
      for (const handler of Array.from(set)) {
        try {
          handler(...args);
        } catch (err) {
          if (root.console && typeof root.console.warn === "function") {
            root.console.warn(`[PyIDM] listener for "${event}" failed:`, err);
          }
        }
      }
    }
    clear() {
      this._handlers.clear();
    }
  }

  const utils = {
    AD_URL_RE,
    VIDEO_EXTENSIONS,
    AUDIO_EXTENSIONS,
    MANIFEST_EXTENSIONS,
    MIME_TO_CONTAINER,
    HLS_MIMES,
    DASH_MIMES,
    sanitizeText,
    sanitizeFilenameStem,
    isHttpUrl,
    canonicalUrl,
    urlExtension,
    normalizeMime,
    codecsFromMime,
    splitCodecs,
    classifyCodecs,
    friendlyCodec,
    inferMediaTypeFromUrlOrMime,
    isMediaMime,
    formatBytes,
    formatBitrate,
    toPositiveInt,
    toPositiveNumber,
    extractJsonObject,
    Emitter,
  };

  PyIDM.utils = utils;
  if (typeof module !== "undefined" && module.exports) module.exports = utils;
})(typeof globalThis !== "undefined" ? globalThis : window);
