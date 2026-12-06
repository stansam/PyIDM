/**
 * PyIDM Normalizer: merged MediaCandidate observations → validated MediaOption objects.
 *
 *  - mergeObservations(): fold every observation of one identity (url + rendition) into one candidate,
 *    preferring metadata from the most authoritative discovery method.
 *  - validate(): reject page URLs, non-media URLs, unverified progressive guesses.
 *  - toOption(): quality-first label ("1080p — MP4"), metadata line, label-independent filename.
 *  - dedupeOptions(): collapse CDN mirrors ONLY when every format-defining attribute matches.
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});
  const U = PyIDM.utils;
  const C = PyIDM.contracts;

  // Higher = more authoritative for metadata.
  const METHOD_PRIORITY = Object.freeze({
    "site-adapter": 5,
    manifest: 4,
    network: 3,
    "player-config": 2,
    dom: 1,
  });

  const MERGE_FIELDS = [
    "mimeType", "width", "height", "bitrate", "codecs", "container", "frameRate",
    "durationSec", "title", "qualityHint", "parentKey", "supersedes", "companionAudioUrl", "variant",
  ];

  const NON_MEDIA_MIME_RE = /^(text\/|application\/(json|xml|javascript|x-javascript|octet-stream-html)|image\/)/i;
  const KNOWN_CONTAINERS = new Set([...U.VIDEO_EXTENSIONS, ...U.AUDIO_EXTENSIONS]);

  function mergeObservations(observations) {
    if (!Array.isArray(observations) || observations.length === 0) return null;
    const sorted = observations
      .slice()
      .sort((a, b) => (METHOD_PRIORITY[b.discoveryMethod] || 0) - (METHOD_PRIORITY[a.discoveryMethod] || 0));
    const merged = Object.assign({}, sorted[0]);

    for (const field of MERGE_FIELDS) {
      if (merged[field] !== null && merged[field] !== undefined) continue;
      for (const obs of sorted) {
        if (obs[field] !== null && obs[field] !== undefined) {
          merged[field] = obs[field];
          break;
        }
      }
    }

    // Size: prefer an exact size over an estimate.
    const exact = sorted.find((o) => o.sizeBytes && !o.sizeIsEstimate);
    const estimate = sorted.find((o) => o.sizeBytes && o.sizeIsEstimate);
    merged.sizeBytes = exact ? exact.sizeBytes : estimate ? estimate.sizeBytes : null;
    merged.sizeIsEstimate = !exact && Boolean(estimate);

    // Manifest/site-adapter resource types are authoritative; otherwise a specific type beats
    // the generic "combined" default that DOM/network observations fall back to.
    const authoritative = sorted.find((o) => o.discoveryMethod === "site-adapter" || o.discoveryMethod === "manifest");
    const specific = sorted.find((o) => o.resourceType !== C.RESOURCE_TYPES.COMBINED);
    if (authoritative) merged.resourceType = authoritative.resourceType;
    else if (specific) merged.resourceType = specific.resourceType;
    // A manifest-typed observation beats a PROGRESSIVE guess.
    const streamTyped = sorted.find((o) => o.mediaType !== C.STREAM_TYPES.PROGRESSIVE);
    if (streamTyped) merged.mediaType = streamTyped.mediaType;

    merged.verified = sorted.some((o) => o.verified);
    merged.isDrm = sorted.some((o) => o.isDrm);
    merged.isLive = sorted.some((o) => o.isLive);
    const times = sorted.map((o) => o.observedAt).filter((t) => typeof t === "number");
    merged.observedAt = times.length ? Math.min(...times) : null;
    merged.discoveredBy = Array.from(new Set(sorted.map((o) => o.discoveryMethod)));
    return merged;
  }

  function resolveContainer(c) {
    const isAudio = c.resourceType === C.RESOURCE_TYPES.AUDIO;
    if (c.container && KNOWN_CONTAINERS.has(c.container)) return c.container;
    if (c.mimeType && U.MIME_TO_CONTAINER[c.mimeType]) return U.MIME_TO_CONTAINER[c.mimeType];
    const ext = U.urlExtension(c.url);
    if (KNOWN_CONTAINERS.has(ext)) return ext;
    if (c.mediaType === C.STREAM_TYPES.HLS || c.mediaType === C.STREAM_TYPES.DASH) {
      // Streams are remuxed by the desktop; these are the output containers it produces.
      if (c.mimeType === "video/webm" || c.mimeType === "audio/webm") return isAudio ? "weba" : "webm";
      return isAudio ? "m4a" : "mp4";
    }
    return null; // genuinely unknown — never pretend it's an MP4
  }

  /** @returns {{ok:boolean, reason?:string}} */
  function validate(c, env = {}) {
    if (!c || !U.isHttpUrl(c.url)) return { ok: false, reason: "non-http-url" };
    if (env.pageUrls && env.pageUrls.has(c.url)) return { ok: false, reason: "page-url" };
    if (c.mimeType && NON_MEDIA_MIME_RE.test(c.mimeType) && !U.HLS_MIMES.has(c.mimeType)) {
      return { ok: false, reason: "non-media-mime" };
    }

    const ext = U.urlExtension(c.url);
    if (c.mediaType === C.STREAM_TYPES.HLS || c.mediaType === C.STREAM_TYPES.DASH) {
      const evidence =
        c.verified ||
        Boolean(c.parentKey) ||
        U.MANIFEST_EXTENSIONS.has(ext) ||
        U.HLS_MIMES.has(c.mimeType || "") ||
        U.DASH_MIMES.has(c.mimeType || "");
      return evidence ? { ok: true } : { ok: false, reason: "unverified-manifest" };
    }

    if (/^(html?|php|aspx?|jsp)$/.test(ext) && !c.verified) return { ok: false, reason: "page-like-url" };
    const evidence =
      c.verified ||
      U.isMediaMime(c.mimeType || "") ||
      U.VIDEO_EXTENSIONS.has(ext) ||
      U.AUDIO_EXTENSIONS.has(ext) ||
      (c.container && KNOWN_CONTAINERS.has(c.container));
    return evidence ? { ok: true } : { ok: false, reason: "unverified-progressive" };
  }

  function qualityLabel(c) {
    const isAudio = c.resourceType === C.RESOURCE_TYPES.AUDIO;
    if (isAudio) {
      if (c.bitrate) return `${Math.round(c.bitrate / 1000)} kbps`;
      return "Audio";
    }
    // Use the short side so portrait 1080×1920 is "1080p", not "1920p".
    const lines = c.width && c.height ? Math.min(c.width, c.height) : c.height;
    if (lines) {
      const fps = c.frameRate && c.frameRate >= 48 ? Math.round(c.frameRate) : null;
      return `${lines}p${fps ? fps : ""}`;
    }
    if (c.qualityHint && /^\d{3,4}p(\d{2})?$/i.test(c.qualityHint)) return c.qualityHint.toLowerCase();
    if ((c.mediaType === C.STREAM_TYPES.HLS || c.mediaType === C.STREAM_TYPES.DASH) && !c.parentKey) return "Auto";
    return c.qualityHint && c.qualityHint.length <= 12 ? c.qualityHint : "Video";
  }

  function resourceLabel(c) {
    if (c.resourceType === C.RESOURCE_TYPES.AUDIO) return "Audio only";
    if (c.resourceType === C.RESOURCE_TYPES.VIDEO) return c.companionAudioUrl ? "Video + Audio" : "Video only";
    return "Video + Audio";
  }

  function metaLine(c) {
    const parts = [];
    if (c.width && c.height) parts.push(`${c.width}×${c.height}`);
    const br = U.formatBitrate(c.bitrate);
    if (br && c.resourceType !== C.RESOURCE_TYPES.AUDIO) parts.push(br);
    const codecNames = Array.from(new Set(U.splitCodecs(c.codecs).map(U.friendlyCodec).filter(Boolean)));
    if (codecNames.length) parts.push(codecNames.join("/"));
    const size = U.formatBytes(c.sizeBytes);
    if (size) parts.push(c.sizeIsEstimate ? `~${size}` : size);
    if (c.isLive) parts.push("LIVE");
    else if (c.mediaType !== C.STREAM_TYPES.PROGRESSIVE) parts.push(c.mediaType);
    return parts.join(" · ");
  }

  function buildFilename(title, container) {
    const stem = U.sanitizeFilenameStem(title, 150) || "Video";
    return container ? `${stem}.${container}` : stem;
  }

  /**
   * @param {Object} c        merged candidate (output of mergeObservations)
   * @param {Object} opts     { playerId, title }
   * @returns {?MediaOption}
   */
  function toOption(c, opts = {}) {
    if (!c) return null;
    const container = resolveContainer(c);
    const format = container ? container.toUpperCase() : c.resourceType === C.RESOURCE_TYPES.AUDIO ? "AUDIO" : "VIDEO";
    const quality = qualityLabel(c);
    const title = U.sanitizeFilenameStem(c.title || opts.title || "", 150) || "Video";
    return {
      id: C.identityKey(c),
      playerId: opts.playerId || c.playerId,
      url: c.url,
      mediaType: c.mediaType,
      resourceType: c.resourceType,
      container,
      format,
      quality,
      label: `${quality} — ${format}`,
      resourceLabel: resourceLabel(c),
      meta: metaLine(c),
      width: c.width,
      height: c.height,
      bitrate: c.bitrate,
      codecs: c.codecs,
      frameRate: c.frameRate,
      sizeBytes: c.sizeBytes,
      sizeStr: U.formatBytes(c.sizeBytes),
      durationSec: c.durationSec,
      title,
      filename: buildFilename(title, container),
      isDrm: Boolean(c.isDrm),
      isLive: Boolean(c.isLive),
      companionAudioUrl: c.companionAudioUrl || null,
      variant: c.variant || null,
      discoveredBy: c.discoveredBy || [c.discoveryMethod],
    };
  }

  /** Format signature — two options are only "the same" if ALL of these match and are known. */
  function formatSignature(o) {
    if (!o.bitrate || !o.container) return null; // too little info to prove equality → keep both
    return [o.mediaType, o.resourceType, o.container, o.width || 0, o.height || 0, o.bitrate, (o.codecs || "").toLowerCase(), o.sizeBytes || 0].join("|");
  }

  function dedupeOptions(options) {
    const seenIds = new Set();
    const seenSignatures = new Map();
    const out = [];
    for (const opt of options) {
      if (seenIds.has(opt.id)) continue;
      seenIds.add(opt.id);
      const sig = formatSignature(opt);
      if (sig) {
        const existing = seenSignatures.get(sig);
        if (existing) {
          // CDN mirror of an identical rendition: keep the first, remember the alternate.
          existing.alternateUrls = (existing.alternateUrls || []).concat(opt.url).slice(0, 4);
          continue;
        }
        seenSignatures.set(sig, opt);
      }
      out.push(opt);
    }
    return out;
  }

  function sortOptions(options) {
    const rank = (o) => (o.resourceType === C.RESOURCE_TYPES.AUDIO ? 1 : 0);
    const lines = (o) => (o.width && o.height ? Math.min(o.width, o.height) : o.height || 0);
    return options.slice().sort((a, b) => {
      if (a.isDrm !== b.isDrm) return a.isDrm ? 1 : -1;
      if (rank(a) !== rank(b)) return rank(a) - rank(b);
      if (lines(b) !== lines(a)) return lines(b) - lines(a);
      // At equal resolution: playable-as-is first, then higher bitrate.
      const combinedA = a.resourceType === C.RESOURCE_TYPES.COMBINED ? 0 : 1;
      const combinedB = b.resourceType === C.RESOURCE_TYPES.COMBINED ? 0 : 1;
      if (combinedA !== combinedB) return combinedA - combinedB;
      return (b.bitrate || 0) - (a.bitrate || 0);
    });
  }

  const normalizer = {
    METHOD_PRIORITY,
    mergeObservations,
    resolveContainer,
    validate,
    qualityLabel,
    metaLine,
    buildFilename,
    toOption,
    dedupeOptions,
    sortOptions,
  };

  PyIDM.normalizer = normalizer;
  if (typeof module !== "undefined" && module.exports) module.exports = normalizer;
})(typeof globalThis !== "undefined" ? globalThis : window);
