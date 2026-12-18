/**
 * PyIDM shared data contracts.
 *
 * Every extractor produces MediaCandidate objects (never touches the overlay).
 * The DiscoveryCoordinator merges, associates and normalises them into MediaOption
 * objects, which are the ONLY data the overlay UI ever receives.
 *
 * @typedef {"video"|"audio"|"combined"} ResourceType
 * @typedef {"dom"|"player-config"|"manifest"|"network"|"site-adapter"} DiscoveryMethod
 * @typedef {"PROGRESSIVE"|"HLS"|"DASH"} StreamType
 *
 * @typedef {Object} MediaCandidate
 * @property {string}  source           Free-form origin tag, e.g. "dom", "network", "hls.js", "youtube", "frame:3".
 * @property {string}  playerId         Owning player id, or UNASSIGNED_PLAYER ("*") when unknown.
 * @property {number}  frameId          Browser frame id (-1 until the frame identity is known).
 * @property {string}  url              Absolute http(s) URL (fragment stripped).
 * @property {?string} mimeType         Normalised MIME (no parameters), when known.
 * @property {?number} width
 * @property {?number} height
 * @property {?number} bitrate          Bits per second.
 * @property {ResourceType} resourceType
 * @property {DiscoveryMethod} discoveryMethod
 *   --- optional enrichments (all nullable) ---
 * @property {StreamType} mediaType
 * @property {?string} codecs           RFC 6381 codec string(s), comma separated.
 * @property {?string} container        Explicit container/extension (mp4, webm, m4a…).
 * @property {?number} sizeBytes        Exact or estimated byte size.
 * @property {boolean} sizeIsEstimate
 * @property {?number} frameRate
 * @property {?number} durationSec
 * @property {boolean} isLive
 * @property {boolean} isDrm
 * @property {?string} title            Media title supplied by an authoritative source (site adapter, JSON-LD).
 * @property {?string} qualityHint      Source-provided quality label ("720p", "hd").
 * @property {?string} variantId        Distinguishes several renditions sharing one URL (DASH representations).
 * @property {?string} parentKey        Identity key of the manifest this candidate was parsed from.
 * @property {?string} supersedes       Identity key of a candidate this one replaces (master → variants).
 * @property {?string} companionAudioUrl Separate audio rendition the desktop must merge with this video.
 * @property {?Object} variant          Opaque descriptor forwarded to the desktop (rendition selection).
 * @property {boolean} verified         Strong evidence this URL is real media (browser loaded it, network saw media headers, manifest parsed).
 * @property {?number} observedAt       Epoch ms when the media was first observed (network/manifest timing association).
 *
 * @typedef {Object} MediaOption
 * @property {string}  id               Stable option id (identity key).
 * @property {string}  playerId
 * @property {string}  url
 * @property {StreamType} mediaType
 * @property {ResourceType} resourceType
 * @property {?string} container        File extension sent to desktop (null when genuinely unknown).
 * @property {string}  format           Badge text, e.g. "MP4".
 * @property {string}  quality          Quality-first label, e.g. "1080p", "1080p60", "128 kbps", "Auto".
 * @property {string}  label            "1080p — MP4".
 * @property {string}  resourceLabel    "Video + Audio" | "Video only" | "Audio only".
 * @property {string}  meta             "1920×1080 · 5.0 Mbps · H.264 · 245 MB".
 * @property {?number} width
 * @property {?number} height
 * @property {?number} bitrate
 * @property {?string} codecs
 * @property {?number} sizeBytes
 * @property {string}  sizeStr
 * @property {string}  title
 * @property {string}  filename         Built from title + container, independent of the label.
 * @property {boolean} isDrm
 * @property {boolean} isLive
 * @property {?string} companionAudioUrl
 * @property {?Object} variant
 * @property {string[]} discoveredBy
 *
 * @typedef {Object} DiscoveryStatus
 * @property {"waiting"|"ready"|"unsupported"} state
 * @property {string} reason
 *
 * IExtractor interface (duck-typed; BaseExtractor provides defaults):
 *   id: string                     unique, stable
 *   start(context): void|Promise   begin observing; context is an ExtractorContext
 *   stop(): void                   release every listener/observer
 *   scan(reason): void|Promise     re-check sources on demand (throttled by the coordinator)
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});
  const U = PyIDM.utils;

  const UNASSIGNED_PLAYER = "*";

  const RESOURCE_TYPES = Object.freeze({ VIDEO: "video", AUDIO: "audio", COMBINED: "combined" });
  const DISCOVERY_METHODS = Object.freeze({
    DOM: "dom",
    PLAYER_CONFIG: "player-config",
    MANIFEST: "manifest",
    NETWORK: "network",
    SITE_ADAPTER: "site-adapter",
  });
  const STREAM_TYPES = Object.freeze({ PROGRESSIVE: "PROGRESSIVE", HLS: "HLS", DASH: "DASH" });
  const DISCOVERY_STATES = Object.freeze({
    IDLE: "idle",
    SCANNING: "scanning",
    PARTIAL: "partial",
    COMPLETE: "complete",
    WAITING: "waiting",
    READY: "ready",
    UNSUPPORTED: "unsupported",
    ERROR: "error",
  });

  const RESOURCE_SET = new Set(Object.values(RESOURCE_TYPES));
  const METHOD_SET = new Set(Object.values(DISCOVERY_METHODS));
  const STREAM_SET = new Set(Object.values(STREAM_TYPES));

  function optString(value, maxLen) {
    if (value === null || value === undefined) return null;
    const s = U.sanitizeText(value, maxLen);
    return s || null;
  }

  /**
   * Validate + coerce a raw object into a MediaCandidate. Returns null when invalid
   * (non-http URL, unknown discovery method, unknown resource type).
   */
  function createCandidate(raw, baseHref) {
    if (!raw || typeof raw !== "object") return null;
    const url = U.canonicalUrl(typeof raw.url === "string" ? raw.url : "", baseHref);
    if (!url) return null;

    const discoveryMethod = typeof raw.discoveryMethod === "string" ? raw.discoveryMethod : "";
    if (!METHOD_SET.has(discoveryMethod)) return null;

    const fullMime = typeof raw.mimeType === "string" ? raw.mimeType : "";
    const mimeType = U.normalizeMime(fullMime) || null;
    const codecs = optString(raw.codecs, 120) || U.codecsFromMime(fullMime);

    let resourceType = typeof raw.resourceType === "string" ? raw.resourceType : "";
    if (!RESOURCE_SET.has(resourceType)) {
      resourceType = inferResourceType(mimeType, codecs);
    }

    let mediaType = typeof raw.mediaType === "string" ? raw.mediaType.toUpperCase() : "";
    if (!STREAM_SET.has(mediaType)) {
      mediaType = U.inferMediaTypeFromUrlOrMime(url, mimeType);
    }

    const playerId = typeof raw.playerId === "string" && raw.playerId ? raw.playerId : UNASSIGNED_PLAYER;
    const frameId = Number.isInteger(raw.frameId) ? raw.frameId : -1;

    return {
      source: optString(raw.source, 40) || discoveryMethod,
      playerId,
      frameId,
      url,
      mimeType,
      width: U.toPositiveInt(raw.width),
      height: U.toPositiveInt(raw.height),
      bitrate: U.toPositiveInt(raw.bitrate),
      resourceType,
      discoveryMethod,
      mediaType,
      codecs: codecs || null,
      container: optString(raw.container, 8) ? optString(raw.container, 8).toLowerCase().replace(/^\./, "") : null,
      sizeBytes: U.toPositiveInt(raw.sizeBytes),
      sizeIsEstimate: Boolean(raw.sizeIsEstimate),
      frameRate: U.toPositiveNumber(raw.frameRate),
      durationSec: U.toPositiveNumber(raw.durationSec),
      isLive: Boolean(raw.isLive),
      isDrm: Boolean(raw.isDrm),
      title: optString(raw.title, 200),
      qualityHint: optString(raw.qualityHint, 24),
      variantId: optString(raw.variantId, 80),
      parentKey: typeof raw.parentKey === "string" ? raw.parentKey : null,
      supersedes: typeof raw.supersedes === "string" ? raw.supersedes : null,
      companionAudioUrl: U.canonicalUrl(raw.companionAudioUrl || "", baseHref),
      variant: raw.variant && typeof raw.variant === "object" ? raw.variant : null,
      verified: Boolean(raw.verified),
      observedAt: typeof raw.observedAt === "number" && isFinite(raw.observedAt) ? raw.observedAt : null,
    };
  }

  function inferResourceType(mimeType, codecs) {
    const c = U.classifyCodecs(codecs);
    if (c.known) {
      if (c.hasVideo && c.hasAudio) return RESOURCE_TYPES.COMBINED;
      if (c.hasVideo) return RESOURCE_TYPES.VIDEO;
      if (c.hasAudio) return RESOURCE_TYPES.AUDIO;
    }
    if (mimeType && mimeType.startsWith("audio/")) return RESOURCE_TYPES.AUDIO;
    return RESOURCE_TYPES.COMBINED;
  }

  /** Identity key: same URL + same rendition id == same observation of the same media. */
  function identityKey(candidate) {
    return `${candidate.url}|${candidate.variantId || ""}`;
  }

  function isExtractor(obj) {
    return Boolean(
      obj &&
        typeof obj.id === "string" &&
        obj.id &&
        typeof obj.start === "function" &&
        typeof obj.stop === "function" &&
        typeof obj.scan === "function"
    );
  }

  /** Convenience base class implementing the IExtractor contract. */
  class BaseExtractor {
    constructor(id) {
      this.id = id;
      this.ctx = null;
      this._disposers = [];
    }
    start(context) {
      this.ctx = context;
    }
    scan(_reason) {}
    stop() {
      for (const dispose of this._disposers.splice(0)) {
        try {
          dispose();
        } catch (_err) {
          // never let cleanup throw
        }
      }
      this.ctx = null;
    }
    /** Track a cleanup function released on stop(). */
    own(dispose) {
      if (typeof dispose === "function") this._disposers.push(dispose);
      return dispose;
    }
  }

  const contracts = {
    UNASSIGNED_PLAYER,
    RESOURCE_TYPES,
    DISCOVERY_METHODS,
    STREAM_TYPES,
    DISCOVERY_STATES,
    createCandidate,
    inferResourceType,
    identityKey,
    isExtractor,
    BaseExtractor,
  };

  PyIDM.contracts = contracts;
  if (typeof module !== "undefined" && module.exports) module.exports = contracts;
})(typeof globalThis !== "undefined" ? globalThis : window);
