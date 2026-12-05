/**
 * PyIDM Floating Media Overlay Manager
 * Encapsulated inside a closed Shadow DOM to avoid host CSS pollution.
 * Pure UI + state machine + option normalization; DOM discovery lives in content.js.
 */

(function (globalScope) {
  "use strict";

  const MEDIA_TYPES = Object.freeze({
    PROGRESSIVE: "PROGRESSIVE",
    HLS: "HLS",
    DASH: "DASH",
    AUDIO_ONLY: "AUDIO_ONLY",
    PAGE_URL: "PAGE_URL",
  });

  const DOWNLOADABLE_MEDIA_TYPES = new Set([
    MEDIA_TYPES.PROGRESSIVE,
    MEDIA_TYPES.HLS,
    MEDIA_TYPES.DASH,
    MEDIA_TYPES.AUDIO_ONLY,
  ]);

  const PILL_STATES = Object.freeze({
    IDLE: "idle",
    SENDING: "sending",
    SUCCESS: "success",
    ERROR: "error",
    OFFLINE: "offline",
  });

  const KNOWN_MEDIA_EXTENSIONS = new Set([
    "mp4",
    "webm",
    "mkv",
    "mov",
    "m4v",
    "avi",
    "flv",
    "ts",
    "mp3",
    "m4a",
    "aac",
    "ogg",
    "opus",
    "wav",
    "flac",
    "m3u8",
    "mpd",
  ]);

  const MIME_TO_EXT = Object.freeze({
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/x-matroska": "mkv",
    "video/quicktime": "mov",
    "video/x-msvideo": "avi",
    "video/x-flv": "flv",
    "video/mp2t": "ts",
    "audio/mpeg": "mp3",
    "audio/mp4": "m4a",
    "audio/aac": "aac",
    "audio/ogg": "ogg",
    "audio/opus": "opus",
    "audio/wav": "wav",
    "audio/flac": "flac",
    "application/vnd.apple.mpegurl": "mp4",
    "application/x-mpegurl": "mp4",
    "application/dash+xml": "mp4",
  });

  const UNSAFE_CONTROL_RE = /[\x00-\x1f\x7f]/g;

  function sanitizeText(value, maxLen = 120) {
    if (value === null || value === undefined) return "";
    return String(value)
      .replace(UNSAFE_CONTROL_RE, " ")
      .replace(/\s+/g, " ")
      .trim()
      .slice(0, maxLen);
  }

  function sanitizeTitle(str) {
    if (!str) return "";
    return String(str)
      .replace(/[\\/*?:"<>|\x00-\x1f\x7f]/g, " ")
      .replace(/\s+/g, " ")
      .trim()
      .slice(0, 100);
  }

  function cleanPageTitle(rawTitle) {
    if (!rawTitle) return "";
    let docTitle = String(rawTitle);
    docTitle = docTitle.replace(
      /\s*[-–—|•]\s*(YouTube|Vimeo|Twitch|Facebook|Twitter|X|DailyMotion|TikTok|Reddit|Instagram).*$/i,
      ""
    );
    docTitle = docTitle.replace(/^(Watch\s+|Video\s*[-–—:]\s*)/i, "");
    return sanitizeTitle(docTitle);
  }

  function isSupportedDownloadUrl(rawUrl, baseHref) {
    if (!rawUrl || typeof rawUrl !== "string") return false;
    const trimmed = rawUrl.trim();
    if (!trimmed) return false;
    const lower = trimmed.toLowerCase();
    if (
      lower.startsWith("blob:") ||
      lower.startsWith("data:") ||
      lower.startsWith("javascript:") ||
      lower.startsWith("about:") ||
      lower.startsWith("mediasource:")
    ) {
      return false;
    }
    try {
      const parsed = baseHref ? new URL(trimmed, baseHref) : new URL(trimmed);
      return parsed.protocol === "http:" || parsed.protocol === "https:";
    } catch (_err) {
      return false;
    }
  }

  function extractExtensionFromUrl(rawUrl, fallbackExt = "mp4", mimeType = "", baseHref = "") {
    if (rawUrl && typeof rawUrl === "string") {
      try {
        const parsed = baseHref ? new URL(rawUrl, baseHref) : new URL(rawUrl);
        const lastSegment = parsed.pathname.split("/").filter(Boolean).pop() || "";
        const dotIdx = lastSegment.lastIndexOf(".");
        if (dotIdx > 0 && dotIdx < lastSegment.length - 1) {
          const ext = lastSegment.slice(dotIdx + 1).toLowerCase();
          if (ext === "m3u8" || ext === "mpd") {
            return fallbackExt || "mp4";
          }
          if (KNOWN_MEDIA_EXTENSIONS.has(ext)) {
            return ext;
          }
        }
      } catch (_err) {
        // Ignore invalid URL and fall back to MIME/default
      }
    }

    if (mimeType && typeof mimeType === "string") {
      const normalizedMime = mimeType.split(";")[0].trim().toLowerCase();
      if (MIME_TO_EXT[normalizedMime]) {
        return MIME_TO_EXT[normalizedMime];
      }
    }

    const cleanFallback = sanitizeText(fallbackExt, 8).toLowerCase().replace(/^\./, "");
    return cleanFallback || "mp4";
  }

  function inferMediaType(rawOption) {
    if (rawOption.media_type && typeof rawOption.media_type === "string") {
      const upper = rawOption.media_type.trim().toUpperCase();
      if (MEDIA_TYPES[upper]) {
        return MEDIA_TYPES[upper];
      }
      return upper;
    }
    if (rawOption.is_audio_only) {
      return MEDIA_TYPES.AUDIO_ONLY;
    }
    const rawType = typeof rawOption.type === "string" ? rawOption.type.trim().toUpperCase() : "";
    if (rawType === "HLS" || rawType === "DASH" || rawType === "PROGRESSIVE" || rawType === "AUDIO_ONLY") {
      return rawType;
    }
    const urlLower = String(rawOption.url || "").toLowerCase();
    if (urlLower.includes(".m3u8")) return MEDIA_TYPES.HLS;
    if (urlLower.includes(".mpd")) return MEDIA_TYPES.DASH;
    return MEDIA_TYPES.PROGRESSIVE;
  }

  /**
   * Normalize and validate a candidate download option.
   * Explicitly returns null for unsupported/non-downloadable types (e.g. PAGE_URL, blob:).
   */
  function normalizeOption(rawOption, defaultTitle = "Video", baseHref = "") {
    if (!rawOption || typeof rawOption !== "object") return null;

    const mediaType = inferMediaType(rawOption);
    if (!DOWNLOADABLE_MEDIA_TYPES.has(mediaType)) {
      return null;
    }

    const rawUrl = typeof rawOption.url === "string" ? rawOption.url.trim() : "";
    if (!isSupportedDownloadUrl(rawUrl, baseHref)) {
      return null;
    }

    let resolvedUrl = rawUrl;
    try {
      resolvedUrl = baseHref ? new URL(rawUrl, baseHref).href : new URL(rawUrl).href;
    } catch (_err) {
      return null;
    }

    const isAudioOnly = mediaType === MEDIA_TYPES.AUDIO_ONLY || Boolean(rawOption.is_audio_only);
    const defaultExt = isAudioOnly ? "m4a" : "mp4";
    const mimeType = sanitizeText(rawOption.mimeType || rawOption.content_type || "", 64);
    const rawContainer = sanitizeText(rawOption.container || rawOption.format || "", 12)
      .toLowerCase()
      .replace(/^\./, "");

    const container =
      rawContainer && rawContainer !== "m3u8" && rawContainer !== "mpd"
        ? rawContainer
        : extractExtensionFromUrl(resolvedUrl, defaultExt, mimeType, baseHref);

    const formatBadge = container.toUpperCase();
    const quality = sanitizeText(rawOption.quality || rawOption.quality_label || "Standard", 48) || "Standard";
    const meta = sanitizeText(rawOption.meta || rawOption.size_str || rawOption.sizeStr || "Stream", 64) || "Stream";
    const title = sanitizeTitle(rawOption.title || defaultTitle) || (isAudioOnly ? "Audio" : "Video");

    const suggestedFilename = sanitizeTitle(
      rawOption.filename || `${title}${quality && quality !== "Standard" ? ` [${quality}]` : ""}`
    );
    const finalFilename = suggestedFilename.toLowerCase().endsWith(`.${container}`)
      ? suggestedFilename
      : `${suggestedFilename}.${container}`;

    return {
      url: resolvedUrl,
      media_type: mediaType,
      title,
      filename: finalFilename,
      container,
      format: formatBadge,
      quality,
      meta,
      size_str: sanitizeText(rawOption.size_str || rawOption.sizeStr || meta, 64),
      is_audio_only: isAudioOnly,
      is_drm_protected: Boolean(rawOption.is_drm_protected),
      variant: rawOption.variantData || rawOption.variant || null,
    };
  }

  function createDownloadSvgIcon(doc) {
    const svgNS = "http://www.w3.org/2000/svg";
    const svg = doc.createElementNS(svgNS, "svg");
    svg.setAttribute("viewBox", "0 0 16 16");
    svg.setAttribute("width", "14");
    svg.setAttribute("height", "14");
    svg.setAttribute("aria-hidden", "true");
    svg.classList.add("pyidm-svg");

    const arrow = doc.createElementNS(svgNS, "path");
    arrow.setAttribute(
      "d",
      "M8 1.5a.75.75 0 0 1 .75.75v6.69l2.22-2.22a.75.75 0 1 1 1.06 1.06l-3.5 3.5a.75.75 0 0 1-1.06 0l-3.5-3.5a.75.75 0 1 1 1.06-1.06l2.22 2.22V2.25A.75.75 0 0 1 8 1.5Z"
    );
    arrow.setAttribute("fill", "currentColor");

    const tray = doc.createElementNS(svgNS, "path");
    tray.setAttribute(
      "d",
      "M2.5 11.75a.75.75 0 0 1 .75.75v1a.25.25 0 0 0 .25.25h9a.25.25 0 0 0 .25-.25v-1a.75.75 0 0 1 1.5 0v1A1.75 1.75 0 0 1 12.5 15h-9A1.75 1.75 0 0 1 1.75 13.25v-1a.75.75 0 0 1 .75-.75Z"
    );
    tray.setAttribute("fill", "currentColor");

    svg.appendChild(arrow);
    svg.appendChild(tray);
    return svg;
  }

  const OVERLAY_CSS = `
    :host {
      all: initial;
      position: fixed;
      z-index: 2147483647;
      pointer-events: none;
      opacity: 0;
      transition: opacity 0.18s ease;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      user-select: none;
    }
    :host(.pyidm-visible) {
      opacity: 1;
      pointer-events: auto;
    }
    .pyidm-wrapper {
      position: relative;
      display: inline-flex;
      flex-direction: column;
      align-items: flex-end;
    }
    .pyidm-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      background: linear-gradient(135deg, #1e293b, #0f172a);
      color: #f8fafc;
      padding: 6px 11px;
      border-radius: 6px;
      font-size: 12px;
      font-weight: 600;
      line-height: 1.2;
      cursor: pointer;
      box-shadow: 0 4px 12px rgba(0, 0, 0, 0.42), 0 0 0 1px rgba(255, 255, 255, 0.14);
      border: none;
      outline: none;
      white-space: nowrap;
      transition: background 0.18s ease, box-shadow 0.18s ease, transform 0.15s ease;
    }
    .pyidm-pill:hover {
      background: linear-gradient(135deg, #2563eb, #1d4ed8);
      box-shadow: 0 6px 16px rgba(37, 99, 235, 0.45), 0 0 0 1px rgba(255, 255, 255, 0.24);
      transform: translateY(-1px);
    }
    .pyidm-pill.muted {
      background: linear-gradient(135deg, #334155, #1e293b);
      color: #cbd5e1;
      opacity: 0.92;
    }
    .pyidm-pill.sending {
      background: linear-gradient(135deg, #1d4ed8, #1e40af);
      cursor: progress;
    }
    .pyidm-pill.success {
      background: linear-gradient(135deg, #059669, #047857);
    }
    .pyidm-pill.error {
      background: linear-gradient(135deg, #dc2626, #991b1b);
    }
    .pyidm-pill.offline {
      background: linear-gradient(135deg, #b45309, #78350f);
    }
    .pyidm-svg {
      flex-shrink: 0;
      display: block;
    }
    .pyidm-count {
      font-size: 11px;
      font-weight: 700;
      background: rgba(255, 255, 255, 0.16);
      padding: 1px 5px;
      border-radius: 10px;
    }
    .pyidm-chevron {
      font-size: 10px;
      opacity: 0.9;
      margin-left: 1px;
    }
    .pyidm-hidden {
      display: none !important;
    }
    .pyidm-banner {
      margin-top: 6px;
      max-width: 320px;
      background: #181825;
      color: #fca5a5;
      font-size: 11px;
      line-height: 1.35;
      padding: 7px 10px;
      border-radius: 6px;
      box-shadow: 0 6px 18px rgba(0, 0, 0, 0.55), 0 0 0 1px rgba(248, 113, 113, 0.35);
      word-break: break-word;
    }
    .pyidm-banner.offline {
      color: #fcd34d;
      box-shadow: 0 6px 18px rgba(0, 0, 0, 0.55), 0 0 0 1px rgba(251, 191, 36, 0.35);
    }
    .pyidm-menu {
      position: absolute;
      top: calc(100% + 6px);
      right: 0;
      min-width: 310px;
      max-width: 440px;
      max-height: 360px;
      overflow-y: auto;
      overflow-x: hidden;
      background: #181825;
      border-radius: 8px;
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.65), 0 0 0 1px rgba(255, 255, 255, 0.12);
      padding: 6px;
      display: none;
      flex-direction: column;
      gap: 4px;
    }
    .pyidm-menu.drop-up {
      top: auto;
      bottom: calc(100% + 6px);
    }
    .pyidm-menu.align-left {
      right: auto;
      left: 0;
    }
    .pyidm-menu.open {
      display: flex;
    }
    .pyidm-menu::-webkit-scrollbar {
      width: 6px;
    }
    .pyidm-menu::-webkit-scrollbar-thumb {
      background: #334155;
      border-radius: 3px;
    }
    .pyidm-menu-header {
      font-size: 11px;
      font-weight: 700;
      text-transform: uppercase;
      color: #94a3b8;
      padding: 6px 8px;
      border-bottom: 1px solid rgba(255, 255, 255, 0.08);
      margin-bottom: 2px;
      letter-spacing: 0.5px;
    }
    .pyidm-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 8px 10px;
      border-radius: 5px;
      color: #e2e8f0;
      cursor: pointer;
      font-size: 12px;
      transition: background 0.15s ease;
    }
    .pyidm-row:hover {
      background: #2563eb;
      color: #ffffff;
    }
    .pyidm-row.is-pending {
      opacity: 0.6;
      cursor: progress;
      pointer-events: none;
    }
    .pyidm-row.is-disabled {
      color: #94a3b8;
      cursor: default;
      background: rgba(255, 255, 255, 0.03);
    }
    .pyidm-row.is-disabled:hover {
      background: rgba(255, 255, 255, 0.03);
      color: #94a3b8;
    }
    .pyidm-left {
      display: flex;
      align-items: center;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      max-width: 240px;
    }
    .pyidm-q {
      font-weight: 700;
      color: #60a5fa;
      margin-right: 6px;
    }
    .pyidm-row:hover .pyidm-q {
      color: #ffffff;
    }
    .pyidm-row.is-disabled .pyidm-q {
      color: #94a3b8;
    }
    .pyidm-fmt {
      font-size: 10px;
      text-transform: uppercase;
      background: rgba(255, 255, 255, 0.1);
      padding: 2px 5px;
      border-radius: 3px;
      margin-right: 8px;
    }
    .pyidm-meta {
      font-size: 11px;
      color: #94a3b8;
      white-space: nowrap;
      margin-left: 8px;
    }
    .pyidm-row:hover .pyidm-meta {
      color: #e2e8f0;
    }
  `;

  class PyIDMVideoOverlay {
    /**
     * @param {HTMLMediaElement} mediaElement
     * @param {Function} onDownloadOptionSelected - Must return Promise<{ok, type, offline, reason}>
     * @param {Object} [options]
     */
    constructor(mediaElement, onDownloadOptionSelected, options = {}) {
      this.video = mediaElement;
      this.onSelect = onDownloadOptionSelected;
      this.doc = options.document || mediaElement.ownerDocument || document;
      this.win = options.window || (this.doc && this.doc.defaultView) || globalScope;
      this.isAudioElement = Boolean(mediaElement && mediaElement.tagName === "AUDIO");
      this.defaultLabel = this.isAudioElement ? "Download this audio" : "Download this video";
      this.requestTimeoutMs = typeof options.requestTimeoutMs === "number" ? options.requestTimeoutMs : 8000;
      this.hoverHideDelayMs = typeof options.hoverHideDelayMs === "number" ? options.hoverHideDelayMs : 2500;
      this.standaloneListeners = Boolean(options.standaloneListeners);
      this.onBeforeToggle = typeof options.onBeforeToggle === "function" ? options.onBeforeToggle : null;

      this.variants = [];
      this.media = [];
      this.options = [];
      this.frameContext = { tabTitle: "", tabUrl: "" };

      this.isMenuOpen = false;
      this.isHoverVisible = false;
      this.isPointerInsideOverlay = false;
      this.isDestroyed = false;

      this._state = PILL_STATES.IDLE;
      this._stateTimer = null;
      this._hoverTimer = null;
      this._requestSeq = 0;
      this._inFlightUrls = new Set();
      this._abortController = typeof AbortController !== "undefined" ? new AbortController() : null;

      this.hostElement = this.doc.createElement("div");
      this.hostElement.className = "pyidm-overlay-root";
      this.shadow = this.hostElement.attachShadow({ mode: "closed" });

      this.render();
      this.attachEvents();
      this.refreshOptions();
      this.updatePosition();
    }

    render() {
      const styleEl = this.doc.createElement("style");
      styleEl.textContent = OVERLAY_CSS;

      const wrapper = this.doc.createElement("div");
      wrapper.className = "pyidm-wrapper";

      this.pillBtn = this.doc.createElement("button");
      this.pillBtn.type = "button";
      this.pillBtn.className = "pyidm-pill";

      this.iconEl = createDownloadSvgIcon(this.doc);
      this.labelEl = this.doc.createElement("span");
      this.labelEl.className = "pyidm-label";
      this.labelEl.textContent = this.defaultLabel;

      this.countEl = this.doc.createElement("span");
      this.countEl.className = "pyidm-count pyidm-hidden";

      this.chevronEl = this.doc.createElement("span");
      this.chevronEl.className = "pyidm-chevron pyidm-hidden";
      this.chevronEl.textContent = "▼";

      this.pillBtn.appendChild(this.iconEl);
      this.pillBtn.appendChild(this.labelEl);
      this.pillBtn.appendChild(this.countEl);
      this.pillBtn.appendChild(this.chevronEl);

      this.bannerEl = this.doc.createElement("div");
      this.bannerEl.className = "pyidm-banner pyidm-hidden";

      this.menuEl = this.doc.createElement("div");
      this.menuEl.className = "pyidm-menu";

      this.menuHeaderEl = this.doc.createElement("div");
      this.menuHeaderEl.className = "pyidm-menu-header";
      this.menuHeaderEl.textContent = "Available Download Options";

      this.optionsContainer = this.doc.createElement("div");

      this.menuEl.appendChild(this.menuHeaderEl);
      this.menuEl.appendChild(this.optionsContainer);

      wrapper.appendChild(this.pillBtn);
      wrapper.appendChild(this.bannerEl);
      wrapper.appendChild(this.menuEl);

      this.shadow.appendChild(styleEl);
      this.shadow.appendChild(wrapper);

      const mountTarget = this._getTargetParent();
      if (mountTarget) {
        mountTarget.appendChild(this.hostElement);
      }
    }

    _listenerOpts(extra = {}) {
      if (this._abortController) {
        return { ...extra, signal: this._abortController.signal };
      }
      return extra;
    }

    attachEvents() {
      this.pillBtn.addEventListener(
        "click",
        (e) => {
          e.stopPropagation();
          this.handlePillClick();
        },
        this._listenerOpts()
      );

      this.hostElement.addEventListener(
        "pointerenter",
        () => {
          this.isPointerInsideOverlay = true;
          this.showTemporarily();
        },
        this._listenerOpts()
      );

      this.hostElement.addEventListener(
        "pointerleave",
        () => {
          this.isPointerInsideOverlay = false;
          this._scheduleHoverHide();
        },
        this._listenerOpts()
      );

      if (this.win && this.win.ResizeObserver) {
        this.resizeObserver = new this.win.ResizeObserver(() => this.updatePosition());
        this.resizeObserver.observe(this.video);
      }

      if (this.standaloneListeners) {
        const update = () => this.updatePosition();
        this.doc.addEventListener(
          "click",
          () => {
            if (this.isMenuOpen) this.closeMenu();
          },
          this._listenerOpts()
        );
        this.doc.addEventListener("scroll", update, this._listenerOpts({ capture: true, passive: true }));
        this.win.addEventListener("resize", update, this._listenerOpts({ passive: true }));
        this.doc.addEventListener("fullscreenchange", update, this._listenerOpts());
      }
    }

    setFrameContext(ctx) {
      if (ctx && typeof ctx === "object") {
        this.frameContext = {
          tabTitle: typeof ctx.tabTitle === "string" ? ctx.tabTitle : "",
          tabUrl: typeof ctx.tabUrl === "string" ? ctx.tabUrl : "",
        };
        this.refreshOptions();
      }
    }

    setVariants(variants) {
      if (Array.isArray(variants)) {
        this.variants = variants;
        this.refreshOptions();
      }
    }

    setMedia(media) {
      if (Array.isArray(media)) {
        this.media = media;
        this.refreshOptions();
      }
    }

    setStreams(variants, media) {
      if (Array.isArray(variants)) this.variants = variants;
      if (Array.isArray(media)) this.media = media;
      this.refreshOptions();
    }

    getActualMediaTitle() {
      // 1. Direct media element attributes
      if (this.video) {
        const vTitle =
          this.video.getAttribute("title") ||
          this.video.getAttribute("aria-label") ||
          this.video.getAttribute("data-title");
        if (vTitle && sanitizeTitle(vTitle)) {
          return sanitizeTitle(vTitle);
        }
      }

      // 2. Site-specific video title selectors
      const selectors = [
        "h1.ytd-watch-metadata yt-formatted-string",
        "#container h1.title yt-formatted-string",
        "ytd-watch-metadata #title h1",
        ".vp-video-header h1",
        "[data-video-title]",
        "meta[property='og:title']",
        "meta[name='twitter:title']",
        "article h1",
        "main h1",
        ".video-title",
        "h1",
      ];

      for (const sel of selectors) {
        const el = this.doc.querySelector(sel);
        if (el) {
          const text = (el.tagName === "META" ? el.getAttribute("content") : el.textContent) || "";
          const cleaned = sanitizeTitle(text);
          if (cleaned && cleaned.length > 2) {
            return cleaned;
          }
        }
      }

      // 3. Top-level tab title preferred when embedded in an iframe
      const inIframe = this.win && this.win.self !== this.win.top;
      if (inIframe && this.frameContext.tabTitle) {
        const cleanedTabTitle = cleanPageTitle(this.frameContext.tabTitle);
        if (cleanedTabTitle) return cleanedTabTitle;
      }

      // 4. Document title (fallback to tab title if document title is empty)
      const cleanedDocTitle = cleanPageTitle(this.doc.title || this.frameContext.tabTitle || "");
      if (cleanedDocTitle) return cleanedDocTitle;

      return this.isAudioElement ? "Audio" : "Video";
    }

    collectOptions() {
      const seenResolutions = new Set();
      const seenUrls = new Set();
      const collected = [];
      const actualTitle = this.getActualMediaTitle();
      const baseHref = (this.win && this.win.location && this.win.location.href) || "";

      const tryPush = (rawOpt, dedupeByResolution = false) => {
        const normalized = normalizeOption(rawOpt, actualTitle, baseHref);
        if (!normalized) return;

        if (seenUrls.has(normalized.url)) return;
        if (dedupeByResolution) {
          const resKey = `${normalized.quality}_${normalized.container}_${normalized.is_audio_only}`;
          if (seenResolutions.has(resKey)) return;
          seenResolutions.add(resKey);
        }

        seenUrls.add(normalized.url);
        collected.push(normalized);
      };

      // 1. Manifest Quality Variants (HLS / DASH) - not attached to <audio>
      if (!this.isAudioElement && Array.isArray(this.variants)) {
        for (const v of this.variants) {
          let label = v.quality_label || "Auto";
          if (label === "1080p") label = "1080p Full HD";
          else if (label === "720p") label = "720p HD";
          else if (label === "480p") label = "480p SD";

          tryPush(
            {
              url: v.url,
              media_type: v.media_type || (String(v.id || "").startsWith("dash") ? MEDIA_TYPES.DASH : MEDIA_TYPES.HLS),
              quality: label,
              container: v.container || (v.is_audio_only ? "m4a" : "mp4"),
              meta:
                v.meta ||
                v.resolution ||
                (v.bitrate_bps ? `${Math.round(v.bitrate_bps / 1000)} kbps` : "Stream"),
              title: actualTitle,
              is_audio_only: Boolean(v.is_audio_only),
              is_drm_protected: Boolean(v.is_drm_protected),
              variantData: v,
            },
            true
          );
        }
      }

      // 2. Standalone Media Files (.mp4, .webm, .mp3, etc.) from Sniffer (preserve sniffer metadata!)
      if (Array.isArray(this.media)) {
        for (const m of this.media) {
          const isAudioMedia =
            m.media_type === MEDIA_TYPES.AUDIO_ONLY ||
            (typeof m.mimeType === "string" && m.mimeType.toLowerCase().startsWith("audio/"));
          if (this.isAudioElement && !isAudioMedia) {
            continue;
          }
          tryPush({
            url: m.url,
            media_type: m.media_type || (isAudioMedia ? MEDIA_TYPES.AUDIO_ONLY : MEDIA_TYPES.PROGRESSIVE),
            quality: m.quality || (isAudioMedia ? "Audio" : "Progressive Video"),
            format: m.format || extractExtensionFromUrl(m.url, isAudioMedia ? "mp3" : "mp4", m.mimeType, baseHref),
            container: m.format || m.container,
            mimeType: m.mimeType,
            meta: m.sizeStr || m.size_str || (isAudioMedia ? "Audio File" : "Full Video"),
            title: m.title || actualTitle,
            is_audio_only: isAudioMedia,
          });
        }
      }

      // 3. Child <source> Elements
      if (this.video && typeof this.video.querySelectorAll === "function") {
        const sources = this.video.querySelectorAll("source");
        for (const s of sources) {
          const sUrl = s.src || s.getAttribute("src");
          const sType = s.type || s.getAttribute("type") || "";
          const ext = extractExtensionFromUrl(sUrl, this.isAudioElement ? "mp3" : "mp4", sType, baseHref);
          const res = this.isAudioElement
            ? "Audio Source"
            : this.video.videoHeight
              ? `${this.video.videoHeight}p`
              : "Source";

          tryPush({
            url: sUrl,
            media_type: this.isAudioElement ? MEDIA_TYPES.AUDIO_ONLY : MEDIA_TYPES.PROGRESSIVE,
            quality: res,
            container: ext,
            mimeType: sType,
            meta: this.isAudioElement ? "HTML5 Audio" : "HTML5 Source",
            title: actualTitle,
            is_audio_only: this.isAudioElement,
          });
        }
      }

      // 4. MediaElement currentSrc / src (Direct Progressive)
      if (this.video) {
        const currentSrc =
          this.video.currentSrc || this.video.src || this.video.getAttribute("src");
        if (currentSrc) {
          const ext = extractExtensionFromUrl(
            currentSrc,
            this.isAudioElement ? "mp3" : "mp4",
            "",
            baseHref
          );
          const res = this.isAudioElement
            ? "Direct Audio"
            : this.video.videoHeight
              ? `${this.video.videoHeight}p`
              : "Standard";

          tryPush({
            url: currentSrc,
            media_type: this.isAudioElement ? MEDIA_TYPES.AUDIO_ONLY : MEDIA_TYPES.PROGRESSIVE,
            quality: res,
            container: ext,
            meta: this.isAudioElement ? "Direct Audio" : "Direct Media",
            title: actualTitle,
            is_audio_only: this.isAudioElement,
          });
        }
      }

      return collected;
    }

    refreshOptions() {
      if (this.isDestroyed) return;
      this.options = this.collectOptions();
      this._renderMenuRows();
      this._syncPillControls();
    }

    _syncPillControls() {
      const count = this.options.length;
      const isMulti = count > 1;
      const isEmpty = count === 0;

      if (isMulti) {
        this.countEl.textContent = `(${count})`;
        this.countEl.classList.remove("pyidm-hidden");
        this.chevronEl.classList.remove("pyidm-hidden");
        this.chevronEl.textContent = this.isMenuOpen ? "▲" : "▼";
      } else {
        this.countEl.textContent = "";
        this.countEl.classList.add("pyidm-hidden");
        this.chevronEl.classList.add("pyidm-hidden");
      }

      this.pillBtn.classList.toggle("muted", isEmpty && this._state === PILL_STATES.IDLE);

      if (this._state === PILL_STATES.IDLE) {
        this.labelEl.textContent = this.defaultLabel;
      }
    }

    _renderMenuRows() {
      while (this.optionsContainer.firstChild) {
        this.optionsContainer.removeChild(this.optionsContainer.firstChild);
      }

      if (this.options.length === 0) {
        const infoRow = this.doc.createElement("div");
        infoRow.className = "pyidm-row is-disabled";

        const left = this.doc.createElement("div");
        left.className = "pyidm-left";
        const q = this.doc.createElement("span");
        q.className = "pyidm-q";
        q.textContent = "Waiting for stream";
        left.appendChild(q);

        const meta = this.doc.createElement("div");
        meta.className = "pyidm-meta";
        meta.textContent = "No direct stream captured yet — play video or stream is protected/MSE";

        infoRow.appendChild(left);
        infoRow.appendChild(meta);
        this.optionsContainer.appendChild(infoRow);
        return;
      }

      for (const opt of this.options) {
        this.optionsContainer.appendChild(this._buildOptionRow(opt));
      }
    }

    _buildOptionRow(option) {
      const row = this.doc.createElement("div");
      row.className = "pyidm-row";
      row.dataset.url = option.url;

      if (option.is_drm_protected) {
        row.classList.add("is-disabled");
      }
      if (this._inFlightUrls.has(option.url)) {
        row.classList.add("is-pending");
      }

      row.title = `${option.title} [${option.quality}] (${option.format}) - ${option.meta}`;

      const left = this.doc.createElement("div");
      left.className = "pyidm-left";

      const qSpan = this.doc.createElement("span");
      qSpan.className = "pyidm-q";
      qSpan.textContent = option.quality;

      const fmtSpan = this.doc.createElement("span");
      fmtSpan.className = "pyidm-fmt";
      fmtSpan.textContent = option.format;

      left.appendChild(qSpan);
      left.appendChild(fmtSpan);

      const metaDiv = this.doc.createElement("div");
      metaDiv.className = "pyidm-meta";
      metaDiv.textContent = option.is_drm_protected ? "DRM Protected" : option.meta;

      row.appendChild(left);
      row.appendChild(metaDiv);

      row.addEventListener("click", (e) => {
        e.stopPropagation();
        if (option.is_drm_protected) {
          this.setState(PILL_STATES.ERROR, "Stream uses DRM encryption and cannot be downloaded.");
          return;
        }
        if (this._inFlightUrls.has(option.url)) {
          return;
        }
        this.closeMenu();
        this.dispatchOption(option);
      });

      return row;
    }

    handlePillClick() {
      if (this.isDestroyed) return;
      this.showTemporarily();

      if (this.onBeforeToggle) {
        this.onBeforeToggle(this);
      }

      const downloadable = this.options.filter((o) => !o.is_drm_protected);
      if (this.options.length === 1 && downloadable.length === 1) {
        const single = downloadable[0];
        if (this._inFlightUrls.has(single.url)) {
          return;
        }
        this.closeMenu();
        this.dispatchOption(single);
        return;
      }

      if (this.isMenuOpen) {
        this.closeMenu();
      } else {
        this.openMenu();
      }
    }

    openMenu() {
      this._renderMenuRows();
      this.updatePosition();
      this.isMenuOpen = true;
      this.menuEl.classList.add("open");
      this._syncPillControls();
      this._updateHostVisibility();
    }

    closeMenu() {
      this.isMenuOpen = false;
      this.menuEl.classList.remove("open");
      this._syncPillControls();
      this._scheduleHoverHide();
    }

    setState(newState, detailMessage = "") {
      if (this.isDestroyed) return;
      if (this._stateTimer) {
        clearTimeout(this._stateTimer);
        this._stateTimer = null;
      }

      this._state = newState;

      this.pillBtn.classList.remove("sending", "success", "error", "offline", "muted");
      this.bannerEl.classList.remove("offline");

      if (newState === PILL_STATES.SENDING) {
        this.pillBtn.classList.add("sending");
        this.labelEl.textContent = "Sending...";
        this._hideBanner();
      } else if (newState === PILL_STATES.SUCCESS) {
        this.pillBtn.classList.add("success");
        this.labelEl.textContent = "Sent to PyIDM ✓";
        this._hideBanner();
        this._stateTimer = setTimeout(() => {
          this._stateTimer = null;
          this.setState(PILL_STATES.IDLE);
        }, 2500);
      } else if (newState === PILL_STATES.ERROR) {
        this.pillBtn.classList.add("error");
        this.labelEl.textContent = "Delivery failed ✕";
        this._showBanner(detailMessage, false);
        this._stateTimer = setTimeout(() => {
          this._stateTimer = null;
          this.setState(PILL_STATES.IDLE);
        }, 4500);
      } else if (newState === PILL_STATES.OFFLINE) {
        this.pillBtn.classList.add("offline");
        this.labelEl.textContent = "PyIDM Offline ✕";
        this._showBanner(detailMessage || "PyIDM desktop app is not running.", true);
        this._stateTimer = setTimeout(() => {
          this._stateTimer = null;
          this.setState(PILL_STATES.IDLE);
        }, 4500);
      } else {
        this._hideBanner();
        this._syncPillControls();
      }

      this._syncPillControls();
      this._updateHostVisibility();
      if (newState === PILL_STATES.IDLE) {
        this._scheduleHoverHide();
      }
    }

    _showBanner(text, isOffline) {
      const clean = sanitizeText(text, 220);
      if (!clean) {
        this._hideBanner();
        return;
      }
      this.bannerEl.textContent = clean;
      this.pillBtn.title = clean;
      this.bannerEl.classList.toggle("offline", Boolean(isOffline));
      this.bannerEl.classList.remove("pyidm-hidden");
    }

    _hideBanner() {
      this.bannerEl.textContent = "";
      this.pillBtn.title = "";
      this.bannerEl.classList.add("pyidm-hidden");
    }

    _setRowPending(url, isPending) {
      const rows = this.optionsContainer.querySelectorAll(".pyidm-row");
      for (const r of rows) {
        if (r.dataset && r.dataset.url === url) {
          r.classList.toggle("is-pending", isPending);
        }
      }
    }

    async dispatchOption(option) {
      if (this.isDestroyed || !option) return;
      if (!DOWNLOADABLE_MEDIA_TYPES.has(option.media_type)) {
        this.setState(PILL_STATES.ERROR, "Unsupported media type.");
        return;
      }
      if (this._inFlightUrls.has(option.url)) {
        return;
      }

      const reqSeq = ++this._requestSeq;
      this._inFlightUrls.add(option.url);
      this._setRowPending(option.url, true);
      this.setState(PILL_STATES.SENDING);

      let timeoutId = null;
      try {
        const sendPromise = Promise.resolve(this.onSelect ? this.onSelect(option) : { ok: false, offline: true, reason: "No handler configured" });
        const timeoutPromise = new Promise((resolve) => {
          timeoutId = setTimeout(() => {
            resolve({
              ok: false,
              offline: true,
              reason: "Request timed out — PyIDM desktop app did not respond.",
            });
          }, this.requestTimeoutMs);
        });

        const result = await Promise.race([sendPromise, timeoutPromise]);
        if (timeoutId) clearTimeout(timeoutId);

        if (this.isDestroyed || reqSeq !== this._requestSeq) {
          return;
        }

        if (result && (result.ok === true || result.type === "DOWNLOAD_ACCEPTED")) {
          this.setState(PILL_STATES.SUCCESS);
          return;
        }

        const reason = sanitizeText(result && result.reason ? result.reason : "", 220);
        const isOffline = Boolean(
          (result && result.offline) ||
            /not running|disconnected|timed out|offline|context invalidated|unavailable/i.test(reason)
        );
        if (isOffline) {
          this.setState(PILL_STATES.OFFLINE, reason || "PyIDM desktop app is not running.");
        } else {
          this.setState(PILL_STATES.ERROR, reason || "PyIDM rejected the download request.");
        }
      } catch (err) {
        if (timeoutId) clearTimeout(timeoutId);
        if (this.isDestroyed || reqSeq !== this._requestSeq) {
          return;
        }
        const msg = sanitizeText(err && err.message ? err.message : "Failed to communicate with extension.", 220);
        this.setState(PILL_STATES.OFFLINE, msg);
      } finally {
        this._inFlightUrls.delete(option.url);
        this._setRowPending(option.url, false);
      }
    }

    showTemporarily() {
      if (this.isDestroyed) return;
      this.isHoverVisible = true;
      this._updateHostVisibility();
      this._scheduleHoverHide();
    }

    _scheduleHoverHide() {
      if (this._hoverTimer) {
        clearTimeout(this._hoverTimer);
        this._hoverTimer = null;
      }
      if (this.isMenuOpen || this.isPointerInsideOverlay || this._state !== PILL_STATES.IDLE) {
        return;
      }
      this._hoverTimer = setTimeout(() => {
        this._hoverTimer = null;
        if (!this.isMenuOpen && !this.isPointerInsideOverlay && this._state === PILL_STATES.IDLE) {
          this.isHoverVisible = false;
          this._updateHostVisibility();
        }
      }, this.hoverHideDelayMs);
    }

    _updateHostVisibility() {
      const shouldShow =
        this.isHoverVisible ||
        this.isMenuOpen ||
        this.isPointerInsideOverlay ||
        this._state !== PILL_STATES.IDLE;
      this.hostElement.classList.toggle("pyidm-visible", shouldShow);
    }

    _getTargetParent() {
      return this.doc.fullscreenElement || this.doc.webkitFullscreenElement || this.doc.body || this.doc.documentElement;
    }

    _isMediaVisible(rect) {
      const minW = this.isAudioElement ? 40 : 120;
      const minH = this.isAudioElement ? 18 : 90;
      const vw = this.win.innerWidth || 0;
      const vh = this.win.innerHeight || 0;

      if (rect.width < minW || rect.height < minH) return false;
      if (rect.bottom < 0 || rect.top > vh || rect.right < 0 || rect.left > vw) return false;

      if (this.win && typeof this.win.getComputedStyle === "function") {
        const style = this.win.getComputedStyle(this.video);
        if (style.display === "none" || style.visibility === "hidden" || parseFloat(style.opacity) === 0) {
          return false;
        }
      }
      return true;
    }

    _isMediaConnected() {
      if (!this.video) return false;
      if (this.doc.contains(this.video)) return true;

      let current = this.video;
      while (current && typeof current.getRootNode === "function") {
        const root = current.getRootNode();
        if (!root || root === current) break;
        if (root === this.doc) return true;
        if (!root.host) break;
        if (this.doc.contains(root.host)) return true;
        current = root.host;
      }
      return false;
    }

    updatePosition() {
      if (this.isDestroyed) return;

      if (!this._isMediaConnected()) {
        this.destroy();
        return;
      }

      const targetParent = this._getTargetParent();
      if (targetParent && this.hostElement.parentElement !== targetParent) {
        targetParent.appendChild(this.hostElement);
      }

      const rect = this.video.getBoundingClientRect();
      if (!this._isMediaVisible(rect)) {
        this.hostElement.style.display = "none";
        return;
      }

      this.hostElement.style.display = "block";

      const vw = this.win.innerWidth || 1024;
      const vh = this.win.innerHeight || 768;
      const pillWidth = (this.pillBtn && this.pillBtn.offsetWidth) || 156;
      const pillHeight = (this.pillBtn && this.pillBtn.offsetHeight) || 28;

      const rawTop = rect.top + 10;
      const clampedTop = Math.max(8, Math.min(vh - pillHeight - 8, rawTop));

      const rawLeft = rect.right - pillWidth - 10;
      const minLeft = Math.max(8, rect.left + 8);
      const maxLeft = Math.max(8, vw - pillWidth - 8);
      const clampedLeft = Math.max(minLeft, Math.min(maxLeft, rawLeft));

      this.hostElement.style.top = `${clampedTop}px`;
      this.hostElement.style.left = `${clampedLeft}px`;

      // Flip menu upward if near viewport bottom, and align left if near left edge
      const spaceBelow = vh - (clampedTop + pillHeight);
      const spaceAbove = clampedTop;
      const dropUp = spaceBelow < 240 && spaceAbove > spaceBelow;
      this.menuEl.classList.toggle("drop-up", dropUp);

      const alignLeft = clampedLeft + pillWidth < 340;
      this.menuEl.classList.toggle("align-left", alignLeft);
    }

    containsEventTarget(target) {
      if (!target) return false;
      return target === this.hostElement || this.hostElement.contains(target);
    }

    destroy() {
      if (this.isDestroyed) return;
      this.isDestroyed = true;

      if (this._stateTimer) {
        clearTimeout(this._stateTimer);
        this._stateTimer = null;
      }
      if (this._hoverTimer) {
        clearTimeout(this._hoverTimer);
        this._hoverTimer = null;
      }
      if (this.resizeObserver) {
        this.resizeObserver.disconnect();
        this.resizeObserver = null;
      }
      if (this._abortController) {
        this._abortController.abort();
      }
      if (this.hostElement && this.hostElement.parentNode) {
        this.hostElement.parentNode.removeChild(this.hostElement);
      }
    }
  }

  const exported = {
    MEDIA_TYPES,
    DOWNLOADABLE_MEDIA_TYPES,
    PILL_STATES,
    sanitizeText,
    sanitizeTitle,
    cleanPageTitle,
    isSupportedDownloadUrl,
    extractExtensionFromUrl,
    normalizeOption,
    PyIDMVideoOverlay,
  };

  if (globalScope) {
    globalScope.PyIDMOverlayKit = exported;
    globalScope.PyIDMVideoOverlay = PyIDMVideoOverlay;
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
