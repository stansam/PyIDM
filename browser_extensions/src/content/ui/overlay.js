/**
 * PyIDM Floating Media Overlay (pure view/controller).
 *
 * Receives ONLY standardized MediaOption[] + DiscoveryStatus via setOptions(); it never scrapes the
 * DOM for media, never holds raw sniffer data and never normalises anything.
 *
 * Kept from the original: closed Shadow DOM, inline CSS, SVG pill, textContent-only rendering,
 * in-flight lock, request sequence guard, timeout, fullscreen re-parenting, drop-up/align-left,
 * hover reveal/auto-hide, single-option direct dispatch.
 *
 * Discovery status (idle pill):  waiting · ready · unsupported
 * Request state machine:         idle → sending → accepted | failed (offline variant) → idle
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});
  const U = PyIDM.utils;
  const M = PyIDM.mediaUtils;

  const PILL_STATES = Object.freeze({
    IDLE: "idle",
    CONNECTING: "connecting",
    SENDING: "sending",
    PROMPTED: "prompted",
    ACCEPTED: "accepted",
    FAILED: "failed",
  });
  const DISCOVERY = Object.freeze({
    IDLE: "idle",
    SCANNING: "scanning",
    PARTIAL: "partial",
    COMPLETE: "complete",
    WAITING: "waiting",
    READY: "ready",
    UNSUPPORTED: "unsupported",
    ERROR: "error",
  });
  const DOWNLOADABLE_STREAM_TYPES = new Set(["PROGRESSIVE", "HLS", "DASH", "YOUTUBE"]);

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
    :host(.pyidm-visible) { opacity: 1; pointer-events: auto; }
    .pyidm-wrapper { position: relative; display: inline-flex; flex-direction: column; align-items: flex-end; }
    .pyidm-pill {
      display: inline-flex; align-items: center; gap: 6px;
      background: linear-gradient(135deg, #1e293b, #0f172a);
      color: #f8fafc; padding: 6px 11px; border-radius: 6px;
      font-size: 12px; font-weight: 600; line-height: 1.2; cursor: pointer;
      box-shadow: 0 4px 12px rgba(0, 0, 0, 0.42), 0 0 0 1px rgba(255, 255, 255, 0.14);
      border: none; outline: none; white-space: nowrap;
      transition: background 0.18s ease, box-shadow 0.18s ease, transform 0.15s ease;
    }
    .pyidm-pill:hover {
      background: linear-gradient(135deg, #2563eb, #1d4ed8);
      box-shadow: 0 6px 16px rgba(37, 99, 235, 0.45), 0 0 0 1px rgba(255, 255, 255, 0.24);
      transform: translateY(-1px);
    }
    .pyidm-pill:focus-visible { box-shadow: 0 0 0 2px #93c5fd; }
    .pyidm-pill.waiting { background: linear-gradient(135deg, #334155, #1e293b); color: #cbd5e1; opacity: 0.92; }
    .pyidm-pill.unsupported { background: linear-gradient(135deg, #3f3f46, #27272a); color: #a1a1aa; }
    .pyidm-pill.connecting { background: linear-gradient(135deg, #334155, #1d4ed8); cursor: progress; }
    .pyidm-pill.sending { background: linear-gradient(135deg, #1d4ed8, #1e40af); cursor: progress; }
    .pyidm-pill.prompted { background: linear-gradient(135deg, #0284c7, #0369a1); }
    .pyidm-pill.accepted { background: linear-gradient(135deg, #059669, #047857); }
    .pyidm-pill.failed { background: linear-gradient(135deg, #dc2626, #991b1b); }
    .pyidm-pill.offline { background: linear-gradient(135deg, #b45309, #78350f); }
    .pyidm-svg { flex-shrink: 0; display: block; }
    .pyidm-count { font-size: 11px; font-weight: 700; background: rgba(255, 255, 255, 0.16); padding: 1px 5px; border-radius: 10px; }
    .pyidm-chevron { font-size: 10px; opacity: 0.9; margin-left: 1px; }
    .pyidm-hidden { display: none !important; }
    .pyidm-banner {
      margin-top: 6px; max-width: 320px; background: #181825; color: #fca5a5;
      font-size: 11px; line-height: 1.35; padding: 7px 10px; border-radius: 6px;
      box-shadow: 0 6px 18px rgba(0, 0, 0, 0.55), 0 0 0 1px rgba(248, 113, 113, 0.35);
      word-break: break-word;
    }
    .pyidm-banner.offline { color: #fcd34d; box-shadow: 0 6px 18px rgba(0, 0, 0, 0.55), 0 0 0 1px rgba(251, 191, 36, 0.35); }
    .pyidm-menu {
      position: absolute; top: calc(100% + 6px); right: 0;
      min-width: 320px; max-width: 440px; max-height: 360px;
      overflow-y: auto; overflow-x: hidden;
      background: #181825; border-radius: 8px;
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.65), 0 0 0 1px rgba(255, 255, 255, 0.12);
      padding: 6px; display: none; flex-direction: column; gap: 2px;
    }
    .pyidm-menu.drop-up { top: auto; bottom: calc(100% + 6px); }
    .pyidm-menu.align-left { right: auto; left: 0; }
    .pyidm-menu.open { display: flex; }
    .pyidm-menu::-webkit-scrollbar { width: 6px; }
    .pyidm-menu::-webkit-scrollbar-thumb { background: #334155; border-radius: 3px; }
    .pyidm-menu-header {
      font-size: 11px; font-weight: 700; text-transform: uppercase; color: #94a3b8;
      padding: 6px 8px; border-bottom: 1px solid rgba(255, 255, 255, 0.08); margin-bottom: 2px; letter-spacing: 0.5px;
    }
    .pyidm-row {
      display: flex; flex-direction: column; gap: 3px;
      padding: 7px 10px; border-radius: 5px; color: #e2e8f0; cursor: pointer;
      font-size: 12px; transition: background 0.15s ease;
    }
    .pyidm-row:hover, .pyidm-row:focus-visible { background: #2563eb; color: #ffffff; outline: none; }
    .pyidm-row.is-pending { opacity: 0.6; cursor: progress; pointer-events: none; }
    .pyidm-row.is-disabled { color: #94a3b8; cursor: default; background: rgba(255, 255, 255, 0.03); }
    .pyidm-row.is-disabled:hover { background: rgba(255, 255, 255, 0.03); color: #94a3b8; }
    .pyidm-line { display: flex; align-items: center; justify-content: space-between; gap: 10px; min-width: 0; }
    .pyidm-label { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .pyidm-q { font-weight: 700; color: #60a5fa; }
    .pyidm-row:hover .pyidm-q { color: #ffffff; }
    .pyidm-row.is-disabled .pyidm-q { color: #94a3b8; }
    .pyidm-fmt { font-weight: 600; }
    .pyidm-kind {
      flex-shrink: 0; font-size: 10px; text-transform: uppercase; letter-spacing: 0.3px;
      background: rgba(255, 255, 255, 0.1); padding: 2px 6px; border-radius: 3px;
    }
    .pyidm-meta { font-size: 11px; color: #94a3b8; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .pyidm-row:hover .pyidm-meta { color: #e2e8f0; }
    .pyidm-row.is-disabled:hover .pyidm-meta { color: #94a3b8; }
  `;

  class PyIDMVideoOverlay {
    /**
     * @param {HTMLMediaElement} mediaElement  element the pill is anchored to (geometry only)
     * @param {(option: MediaOption) => Promise<{ok:boolean, offline?:boolean, reason?:string}>} onSelect
     * @param {Object} [options]
     */
    constructor(mediaElement, onSelect, options = {}) {
      this.video = mediaElement;
      this.onSelect = typeof onSelect === "function" ? onSelect : null;
      this.doc = options.document || mediaElement.ownerDocument || document;
      this.win = options.window || (this.doc && this.doc.defaultView) || root;
      this.isAudioElement = Boolean(mediaElement && mediaElement.tagName === "AUDIO");
      this.defaultLabel = this.isAudioElement ? "Download this audio" : "Download this video";
      this.unsupportedLabel = this.isAudioElement ? "Can't download this audio" : "Can't download this video";
      this.requestTimeoutMs = typeof options.requestTimeoutMs === "number" ? options.requestTimeoutMs : 68000;
      this.hoverHideDelayMs = typeof options.hoverHideDelayMs === "number" ? options.hoverHideDelayMs : 2500;
      this.onBeforeToggle = typeof options.onBeforeToggle === "function" ? options.onBeforeToggle : null;

      this.options = [];
      this.discovery = { state: DISCOVERY.WAITING, reason: "" };

      this.isMenuOpen = false;
      this.isHoverVisible = false;
      this.isPointerInsideOverlay = false;
      this.isDestroyed = false;

      this._state = PILL_STATES.IDLE;
      this._offline = false;
      this._stateTimer = null;
      this._hoverTimer = null;
      this._requestSeq = 0;
      this._inFlight = new Set(); // option ids
      this._abortController = typeof AbortController !== "undefined" ? new AbortController() : null;

      this.hostElement = this.doc.createElement("div");
      this.hostElement.className = "pyidm-overlay-root";
      this.shadow = this.hostElement.attachShadow({ mode: "closed" });

      this.render();
      this.attachEvents();
      this._renderMenuRows();
      this._syncPillControls();
      this.updatePosition();
    }

    // ------------------------------------------------------------ public data API

    /**
     * @param {MediaOption[]} options   already normalised, deduplicated and sorted
     * @param {{state:"waiting"|"ready"|"unsupported", reason?:string}} status
     */
    setOptions(options, status) {
      if (this.isDestroyed) return;
      this.options = Array.isArray(options) ? options.filter((o) => o && typeof o.url === "string") : [];
      const state = status && Object.values(DISCOVERY).includes(status.state) ? status.state : DISCOVERY.WAITING;
      this.discovery = { state, reason: U.sanitizeText((status && status.reason) || "", 200) };
      this._renderMenuRows();
      this._syncPillControls();
    }

    get state() {
      return this._state;
    }

    // ------------------------------------------------------------ rendering

    render() {
      const styleEl = this.doc.createElement("style");
      styleEl.textContent = OVERLAY_CSS;
      const wrapper = this.doc.createElement("div");
      wrapper.className = "pyidm-wrapper";

      this.pillBtn = this.doc.createElement("button");
      this.pillBtn.type = "button";
      this.pillBtn.className = "pyidm-pill";
      this.pillBtn.setAttribute("aria-haspopup", "menu");
      this.pillBtn.setAttribute("aria-expanded", "false");

      this.iconEl = createDownloadSvgIcon(this.doc);
      this.labelEl = this.doc.createElement("span");
      this.labelEl.className = "pyidm-pill-label";
      this.labelEl.textContent = this.defaultLabel;
      this.countEl = this.doc.createElement("span");
      this.countEl.className = "pyidm-count pyidm-hidden";
      this.chevronEl = this.doc.createElement("span");
      this.chevronEl.className = "pyidm-chevron pyidm-hidden";
      this.chevronEl.textContent = "▼";
      this.pillBtn.append(this.iconEl, this.labelEl, this.countEl, this.chevronEl);

      this.bannerEl = this.doc.createElement("div");
      this.bannerEl.className = "pyidm-banner pyidm-hidden";
      this.bannerEl.setAttribute("role", "status");

      this.menuEl = this.doc.createElement("div");
      this.menuEl.className = "pyidm-menu";
      this.menuEl.setAttribute("role", "menu");
      this.menuHeaderEl = this.doc.createElement("div");
      this.menuHeaderEl.className = "pyidm-menu-header";
      this.menuHeaderEl.textContent = "Available Download Options";
      this.optionsContainer = this.doc.createElement("div");
      this.menuEl.append(this.menuHeaderEl, this.optionsContainer);

      wrapper.append(this.pillBtn, this.bannerEl, this.menuEl);
      this.shadow.append(styleEl, wrapper);

      const mountTarget = this._getTargetParent();
      if (mountTarget) mountTarget.appendChild(this.hostElement);
    }

    _listenerOpts(extra = {}) {
      return this._abortController ? Object.assign({}, extra, { signal: this._abortController.signal }) : extra;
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
      this.hostElement.addEventListener(
        "keydown",
        (e) => {
          if (e.key === "Escape" && this.isMenuOpen) {
            e.stopPropagation();
            this.closeMenu();
            this.pillBtn.focus();
          }
        },
        this._listenerOpts()
      );
      if (this.win && this.win.ResizeObserver) {
        this.resizeObserver = new this.win.ResizeObserver(() => this.updatePosition());
        this.resizeObserver.observe(this.video);
      }
    }

    _downloadable() {
      return this.options.filter((o) => !o.isDrm);
    }

    _syncPillControls() {
      const downloadable = this._downloadable();
      const count = downloadable.length;
      const isMulti = count > 1;

      this.countEl.textContent = isMulti ? `(${count})` : "";
      this.countEl.classList.toggle("pyidm-hidden", !isMulti);
      this.chevronEl.classList.toggle("pyidm-hidden", !isMulti);
      this.chevronEl.textContent = this.isMenuOpen ? "▲" : "▼";
      this.pillBtn.setAttribute("aria-expanded", this.isMenuOpen ? "true" : "false");

      if (this._state !== PILL_STATES.IDLE) {
        this.pillBtn.disabled = false;
        return;
      }

      const d = this.discovery.state;
      const showUnsupported = d === DISCOVERY.UNSUPPORTED && count === 0;
      const showError = d === DISCOVERY.ERROR && count === 0;
      const showScanning = (d === DISCOVERY.SCANNING || d === DISCOVERY.PARTIAL) && count === 0;
      const showWaiting = (d === DISCOVERY.WAITING || d === DISCOVERY.IDLE) && count === 0;

      this.pillBtn.classList.toggle("unsupported", showUnsupported || showError);
      this.pillBtn.classList.toggle("waiting", showWaiting || showScanning);

      // Keep the pill interactive so users can open the explanatory menu or trigger a rescan.
      this.pillBtn.disabled = false;

      if (showUnsupported) {
        this.labelEl.textContent = this.unsupportedLabel;
      } else if (showError) {
        this.labelEl.textContent = "Discovery error";
      } else if (showScanning) {
        this.labelEl.textContent = "Scanning…";
      } else {
        this.labelEl.textContent = this.defaultLabel;
      }

      this.pillBtn.title = showUnsupported || showWaiting || showScanning || showError ? this.discovery.reason || "" : "";
    }

    _statusRow(title, detail) {
      const row = this.doc.createElement("div");
      row.className = "pyidm-row is-disabled";
      const line = this.doc.createElement("div");
      line.className = "pyidm-line";
      const q = this.doc.createElement("span");
      q.className = "pyidm-q";
      q.textContent = title;
      line.appendChild(q);
      const meta = this.doc.createElement("div");
      meta.className = "pyidm-meta";
      meta.textContent = detail;
      meta.style.whiteSpace = "normal";
      row.append(line, meta);
      return row;
    }

    _renderMenuRows() {
      // S9B: Incremental rendering to preserve focus and scroll.
      const existingRows = new Map();
      for (const row of this.optionsContainer.querySelectorAll(".pyidm-row[data-option-id]")) {
        existingRows.set(row.dataset.optionId, row);
      }

      if (this.options.length === 0) {
        let row;
        if (this.discovery.state === DISCOVERY.UNSUPPORTED) {
          row = this._statusRow("Not downloadable", this.discovery.reason || "This media is protected or streamed in an unsupported way.");
        } else if (this.discovery.state === DISCOVERY.ERROR) {
          row = this._statusRow("Discovery error", this.discovery.reason || "Media discovery encountered an error.");
        } else if (this.discovery.state === DISCOVERY.SCANNING) {
          row = this._statusRow("Scanning for media…", this.discovery.reason || "Checking page and network streams.");
        } else {
          row = this._statusRow("Waiting for media…", this.discovery.reason || "Play the media to detect available formats.");
        }
        this.optionsContainer.replaceChildren(row);
        return;
      }

      // Clear any placeholder status rows before rendering real option rows.
      for (const child of Array.from(this.optionsContainer.childNodes)) {
        if (!child.dataset || !child.dataset.optionId) child.remove();
      }

      const fragment = this.doc.createDocumentFragment();
      for (const opt of this.options) {
        let row = existingRows.get(opt.id);
        if (row) {
          // Update existing row metadata.
          this._updateOptionRow(row, opt);
          existingRows.delete(opt.id);
        } else {
          row = this._buildOptionRow(opt);
        }
        fragment.appendChild(row);
      }

      // Remove orphaned rows.
      for (const row of existingRows.values()) row.remove();
      
      // Re-append in order.
      this.optionsContainer.appendChild(fragment);
    }

    _updateOptionRow(row, option) {
      row.tabIndex = option.isDrm ? -1 : 0;
      row.classList.toggle("is-disabled", option.isDrm);
      row.classList.toggle("is-pending", this._inFlight.has(option.id));
      row.title = option.filename || "";
      const meta = row.querySelector(".pyidm-meta");
      if (meta) {
        meta.textContent = option.isDrm ? "DRM protected — cannot be downloaded" : option.meta || "";
        meta.classList.toggle("pyidm-hidden", !meta.textContent);
      }
    }

    _buildOptionRow(option) {
      const row = this.doc.createElement("div");
      row.className = "pyidm-row";
      row.dataset.optionId = option.id;
      row.setAttribute("role", "menuitem");
      this._updateOptionRow(row, option);

      const line = this.doc.createElement("div");
      line.className = "pyidm-line";
      const label = this.doc.createElement("span");
      label.className = "pyidm-label";
      const q = this.doc.createElement("span");
      q.className = "pyidm-q";
      q.textContent = option.quality;
      const fmt = this.doc.createElement("span");
      fmt.className = "pyidm-fmt";
      fmt.textContent = ` — ${option.format}`;
      label.append(q, fmt);
      const kind = this.doc.createElement("span");
      kind.className = "pyidm-kind";
      kind.textContent = option.resourceLabel || "";
      line.append(label, kind);

      const meta = this.doc.createElement("div");
      meta.className = "pyidm-meta";

      row.append(line, meta);
      this._updateOptionRow(row, option);

      const activate = (e) => {
        e.stopPropagation();
        if (option.isDrm) return;
        if (this._inFlight.has(option.id)) return;
        this.closeMenu();
        this.dispatchOption(option);
      };
      row.addEventListener("click", activate);
      row.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          activate(e);
        } else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
          // S9A: Basic keyboard navigation.
          e.preventDefault();
          const rows = Array.from(this.optionsContainer.querySelectorAll(".pyidm-row:not(.is-disabled)"));
          const idx = rows.indexOf(row);
          const next = rows[idx + (e.key === "ArrowDown" ? 1 : -1)];
          if (next) next.focus();
        }
      });
      return row;
    }

    // ------------------------------------------------------------ interaction

    handlePillClick() {
      if (this.isDestroyed) return;
      this.showTemporarily();
      if (this.onBeforeToggle) this.onBeforeToggle(this);

      const downloadable = this._downloadable();
      const isSettled = this.discovery.state !== DISCOVERY.SCANNING && this.discovery.state !== DISCOVERY.PARTIAL;
      if (downloadable.length === 1 && isSettled) {
        const single = downloadable[0];
        if (this._inFlight.has(single.id)) return;
        this.closeMenu();
        this.dispatchOption(single);
        return;
      }
      if (this.isMenuOpen) this.closeMenu();
      else this.openMenu();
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

    _failureLabelAndFallback(errorCode, isOffline) {
      switch (errorCode) {
        case "HOST_NOT_REGISTERED":
          return {
            label: "Host not registered ✕",
            fallbackReason: "PyIDM native host is not registered. Run register_host.py or register in Settings.",
            useOfflineStyle: true,
          };
        case "HOST_FORBIDDEN":
          return {
            label: "Host access denied ✕",
            fallbackReason: "Extension ID is not authorized in the native host manifest.",
            useOfflineStyle: true,
          };
        case "HOST_LAUNCH_FAILED":
          return {
            label: "Host launcher failed ✕",
            fallbackReason: "PyIDM native host launcher failed to start.",
            useOfflineStyle: true,
          };
        case "CONNECTION_LOST":
          return {
            label: "Connection lost ✕",
            fallbackReason: "Connection to PyIDM native host was lost.",
            useOfflineStyle: true,
          };
        case "INVALID_RESPONSE":
          return {
            label: "Invalid response ✕",
            fallbackReason: "Received an invalid response from PyIDM.",
            useOfflineStyle: false,
          };
        case "PYIDM_UNAVAILABLE":
          return {
            label: "PyIDM unavailable ✕",
            fallbackReason: "PyIDM desktop app is unavailable.",
            useOfflineStyle: true,
          };
        case "REQUEST_CANCELLED":
        case "REQUEST_REJECTED":
          return {
            label: "Request rejected ✕",
            fallbackReason: "PyIDM rejected the download request.",
            useOfflineStyle: false,
          };
        default:
          if (isOffline) {
            return {
              label: "PyIDM unavailable ✕",
              fallbackReason: "PyIDM desktop app is unavailable.",
              useOfflineStyle: true,
            };
          }
          return {
            label: "Request rejected ✕",
            fallbackReason: "PyIDM rejected the download request.",
            useOfflineStyle: false,
          };
      }
    }

    setState(newState, detailMessage = "", { offline = false, errorCode = "" } = {}) {
      if (this.isDestroyed) return;
      if (this._stateTimer) {
        clearTimeout(this._stateTimer);
        this._stateTimer = null;
      }
      this._state = newState;
      this._offline = newState === PILL_STATES.FAILED && Boolean(offline);
      this.pillBtn.classList.remove("connecting", "sending", "prompted", "accepted", "failed", "offline", "waiting", "unsupported");
      this.bannerEl.classList.remove("offline");

      const backToIdle = (ms) => {
        this._stateTimer = setTimeout(() => {
          this._stateTimer = null;
          this.setState(PILL_STATES.IDLE);
        }, ms);
      };

      if (newState === PILL_STATES.CONNECTING) {
        this.pillBtn.classList.add("connecting");
        this.labelEl.textContent = "Connecting…";
        this._hideBanner();
      } else if (newState === PILL_STATES.SENDING) {
        this.pillBtn.classList.add("sending");
        this.labelEl.textContent = "Sending request…";
        this._hideBanner();
      } else if (newState === PILL_STATES.PROMPTED) {
        this.pillBtn.classList.add("prompted");
        this.labelEl.textContent = "Awaiting confirmation…";
        this._showBanner("Check PyIDM desktop app for the download prompt.", false);
        backToIdle(15000);
      } else if (newState === PILL_STATES.ACCEPTED) {
        this.pillBtn.classList.add("accepted");
        this.labelEl.textContent = "Request accepted ✓";
        this._hideBanner();
        backToIdle(2500);
      } else if (newState === PILL_STATES.FAILED) {
        const failureMeta = this._failureLabelAndFallback(errorCode, this._offline);
        this.pillBtn.classList.add(failureMeta.useOfflineStyle ? "offline" : "failed");
        this.labelEl.textContent = failureMeta.label;
        this._showBanner(detailMessage || failureMeta.fallbackReason, failureMeta.useOfflineStyle);
        backToIdle(5500);
      } else {
        this._hideBanner();
      }
      this._syncPillControls();
      this._updateHostVisibility();
      if (newState === PILL_STATES.IDLE) this._scheduleHoverHide();
    }

    _showBanner(text, isOffline) {
      const clean = U.sanitizeText(text, 220);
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

    _setRowPending(optionId, isPending) {
      for (const r of this.optionsContainer.querySelectorAll(".pyidm-row")) {
        if (r.dataset && r.dataset.optionId === optionId) r.classList.toggle("is-pending", isPending);
      }
    }

    async dispatchOption(option) {
      if (this.isDestroyed || !option) return;
      if (!DOWNLOADABLE_STREAM_TYPES.has(option.mediaType) || !U.isHttpUrl(option.url)) {
        this.setState(PILL_STATES.FAILED, "Unsupported media type.", { errorCode: "REQUEST_REJECTED" });
        return;
      }
      if (this._inFlight.has(option.id)) return;

      const reqSeq = ++this._requestSeq;
      this._inFlight.add(option.id);
      this._setRowPending(option.id, true);
      this.setState(PILL_STATES.CONNECTING);

      const reportStage = (stage) => {
        if (this.isDestroyed || reqSeq !== this._requestSeq) return;
        if (stage === "sending" && this._state === PILL_STATES.CONNECTING) {
          this.setState(PILL_STATES.SENDING);
        }
      };

      let timeoutId = null;
      try {
        const sendPromise = Promise.resolve(
          this.onSelect
            ? this.onSelect(option, reportStage)
            : { ok: false, errorCode: "PYIDM_UNAVAILABLE", offline: true, reason: "No handler configured" }
        );
        const timeoutPromise = new Promise((resolve) => {
          timeoutId = setTimeout(
            () =>
              resolve({
                ok: false,
                errorCode: "PYIDM_UNAVAILABLE",
                offline: true,
                reason: "Request timed out — PyIDM desktop app did not respond.",
              }),
            this.requestTimeoutMs
          );
        });
        const result = await Promise.race([sendPromise, timeoutPromise]);
        clearTimeout(timeoutId);
        if (this.isDestroyed || reqSeq !== this._requestSeq) return;

        if (result && result.ok === true) {
          if (result.status === "awaiting_confirmation") {
            this.setState(PILL_STATES.PROMPTED);
          } else {
            this.setState(PILL_STATES.ACCEPTED);
          }
          return;
        }
        const reason = U.sanitizeText(result && result.reason ? result.reason : "", 220);
        const errorCode = result && typeof result.errorCode === "string" ? result.errorCode : "";
        const offline = Boolean(
          (result && result.offline) ||
            (!errorCode && /not running|offline|timed out|context invalidated|unavailable/i.test(reason))
        );
        this.setState(PILL_STATES.FAILED, reason, { offline, errorCode });
      } catch (err) {
        clearTimeout(timeoutId);
        if (this.isDestroyed || reqSeq !== this._requestSeq) return;
        this.setState(
          PILL_STATES.FAILED,
          U.sanitizeText((err && err.message) || "Failed to communicate with extension.", 220),
          { offline: true, errorCode: "PYIDM_UNAVAILABLE" }
        );
      } finally {
        this._inFlight.delete(option.id);
        this._setRowPending(option.id, false);
      }
    }

    // ------------------------------------------------------------ visibility & geometry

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
      if (this.isMenuOpen || this.isPointerInsideOverlay || this._state !== PILL_STATES.IDLE) return;
      this._hoverTimer = setTimeout(() => {
        this._hoverTimer = null;
        if (!this.isMenuOpen && !this.isPointerInsideOverlay && this._state === PILL_STATES.IDLE) {
          this.isHoverVisible = false;
          this._updateHostVisibility();
        }
      }, this.hoverHideDelayMs);
    }

    _updateHostVisibility() {
      const shouldShow = this.isHoverVisible || this.isMenuOpen || this.isPointerInsideOverlay || this._state !== PILL_STATES.IDLE;
      this.hostElement.classList.toggle("pyidm-visible", shouldShow);
    }

    _getTargetParent() {
      return this.doc.fullscreenElement || this.doc.webkitFullscreenElement || this.doc.body || this.doc.documentElement;
    }

    isMediaVisible(rect) {
      return M.isMediaVisible(this.video, this.win, rect);
    }

    updatePosition() {
      if (this.isDestroyed) return;
      if (!M.isMediaConnected(this.video, this.doc)) {
        this.destroy();
        return;
      }
      const targetParent = this._getTargetParent();
      if (targetParent && this.hostElement.parentElement !== targetParent) targetParent.appendChild(this.hostElement);

      const rect = this.video.getBoundingClientRect();
      if (!this.isMediaVisible(rect)) {
        this.hostElement.style.display = "none";
        return;
      }
      this.hostElement.style.display = "block";

      const vw = this.win.innerWidth || 1024;
      const vh = this.win.innerHeight || 768;
      const pillWidth = (this.pillBtn && this.pillBtn.offsetWidth) || 156;
      const pillHeight = (this.pillBtn && this.pillBtn.offsetHeight) || 28;

      const clampedTop = Math.max(8, Math.min(vh - pillHeight - 8, rect.top + 10));
      const minLeft = Math.max(8, rect.left + 8);
      const maxLeft = Math.max(8, vw - pillWidth - 8);
      const clampedLeft = Math.max(minLeft, Math.min(maxLeft, rect.right - pillWidth - 10));
      this.hostElement.style.top = `${clampedTop}px`;
      this.hostElement.style.left = `${clampedLeft}px`;

      const spaceBelow = vh - (clampedTop + pillHeight);
      this.menuEl.classList.toggle("drop-up", spaceBelow < 240 && clampedTop > spaceBelow);
      this.menuEl.classList.toggle("align-left", clampedLeft + pillWidth < 340);
    }

    containsEventTarget(target) {
      if (!target) return false;
      return target === this.hostElement || this.hostElement.contains(target);
    }

    destroy() {
      if (this.isDestroyed) return;
      this.isDestroyed = true;
      clearTimeout(this._stateTimer);
      clearTimeout(this._hoverTimer);
      this._stateTimer = null;
      this._hoverTimer = null;
      if (this.resizeObserver) {
        this.resizeObserver.disconnect();
        this.resizeObserver = null;
      }
      if (this._abortController) this._abortController.abort();
      if (this.hostElement && this.hostElement.parentNode) this.hostElement.parentNode.removeChild(this.hostElement);
    }
  }

  PyIDMVideoOverlay.PILL_STATES = PILL_STATES;
  PyIDMVideoOverlay.DISCOVERY = DISCOVERY;

  PyIDM.PyIDMVideoOverlay = PyIDMVideoOverlay;
  PyIDM.PILL_STATES = PILL_STATES;
  if (typeof module !== "undefined" && module.exports) module.exports = { PyIDMVideoOverlay, PILL_STATES, DISCOVERY };
})(typeof globalThis !== "undefined" ? globalThis : window);
