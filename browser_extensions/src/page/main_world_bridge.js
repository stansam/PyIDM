/**
 * PyIDM MAIN-world bridge (content script with "world": "MAIN", run_at document_start).
 *
 * Runs in the page's own JavaScript world so it can see player libraries the isolated content
 * scripts cannot. It is deliberately read-only and tiny:
 *   - wraps hls.js loadSource/attachMedia, dash.js initialize/attachSource/attachView and Shaka
 *     load/attach so a manifest URL is reported together with the exact <video> it plays in;
 *   - answers probes ("players", "youtube", "vimeo") with plain JSON;
 *   - reports SPA navigations (pushState/replaceState/popstate).
 *
 * Elements are referenced across worlds via a data-pyidm-ref attribute (DOM is shared).
 * Messages are JSON strings in CustomEvent.detail. Nothing here trusts or executes incoming data.
 */
(function () {
  "use strict";

  if (window.__pyidmBridgeInstalled) return;
  try {
    Object.defineProperty(window, "__pyidmBridgeInstalled", { value: true, configurable: false });
  } catch (_err) {
    return;
  }

  const TO_EXTENSION = "pyidm:bridge";
  const FROM_EXTENSION = "pyidm:bridge-request";
  const MAX_SOURCES = 40;
  const OriginalCustomEvent = window.CustomEvent;
  const originalDispatch = EventTarget.prototype.dispatchEvent;

  function send(kind, payload) {
    let detail;
    try {
      detail = JSON.stringify(Object.assign({}, payload, { kind }));
    } catch (_err) {
      return;
    }
    try {
      originalDispatch.call(document, new OriginalCustomEvent(TO_EXTENSION, { detail }));
    } catch (_err) {
      // ignore
    }
  }

  function abs(url) {
    if (typeof url !== "string" || !url) return null;
    try {
      const u = new URL(url, location.href);
      return u.protocol === "http:" || u.protocol === "https:" ? u.href : null;
    } catch (_err) {
      return null;
    }
  }

  function refFor(el) {
    if (!el || el.nodeType !== 1) return null;
    let ref = el.getAttribute("data-pyidm-ref");
    if (!ref) {
      ref = `r${Math.random().toString(36).slice(2, 10)}`;
      try {
        el.setAttribute("data-pyidm-ref", ref);
      } catch (_err) {
        return null;
      }
    }
    return ref;
  }

  function safeWrap(obj, name, makeWrapper) {
    try {
      const original = obj && obj[name];
      if (typeof original !== "function" || original.__pyidmWrapped) return;
      const wrapped = makeWrapper(original);
      wrapped.__pyidmWrapped = true;
      obj[name] = wrapped;
    } catch (_err) {
      // frozen / non-writable: skip silently
    }
  }

  /** Patch a library global now, or as soon as the page assigns it. */
  function hookGlobal(name, patch) {
    if (window[name]) {
      try {
        patch(window[name]);
      } catch (_err) {
        // ignore
      }
      return;
    }
    let value;
    try {
      Object.defineProperty(window, name, {
        configurable: true,
        enumerable: true,
        get() {
          return value;
        },
        set(v) {
          value = v;
          try {
            if (v) patch(v);
          } catch (_err) {
            // ignore
          }
        },
      });
    } catch (_err) {
      // property not configurable — library will not be hooked; network discovery still applies
    }
  }

  function reportSource(lib, url, media, mimeType) {
    const u = abs(url);
    if (!u) return;
    send("player-source", { lib, url: u, ref: refFor(media), mimeType: mimeType || null });
  }

  // ---------------------------------------------------------------- hls.js
  hookGlobal("Hls", (Hls) => {
    const proto = Hls && Hls.prototype;
    if (!proto) return;
    safeWrap(proto, "loadSource", (orig) =>
      function (url) {
        this.__pyidmUrl = url;
        if (this.__pyidmMedia) reportSource("hls.js", url, this.__pyidmMedia, "application/x-mpegurl");
        return orig.apply(this, arguments);
      }
    );
    safeWrap(proto, "attachMedia", (orig) =>
      function (media) {
        this.__pyidmMedia = media;
        if (this.__pyidmUrl) reportSource("hls.js", this.__pyidmUrl, media, "application/x-mpegurl");
        return orig.apply(this, arguments);
      }
    );
  });

  // ---------------------------------------------------------------- dash.js
  function patchDashPlayer(player) {
    if (!player || player.__pyidmPatched) return;
    player.__pyidmPatched = true;
    const report = () => {
      if (player.__pyidmUrl && player.__pyidmView) reportSource("dash.js", player.__pyidmUrl, player.__pyidmView, "application/dash+xml");
    };
    safeWrap(player, "initialize", (orig) =>
      function (view, url) {
        if (view) player.__pyidmView = view;
        if (typeof url === "string") player.__pyidmUrl = url;
        report();
        return orig.apply(this, arguments);
      }
    );
    safeWrap(player, "attachView", (orig) =>
      function (view) {
        player.__pyidmView = view;
        report();
        return orig.apply(this, arguments);
      }
    );
    safeWrap(player, "attachSource", (orig) =>
      function (url) {
        if (typeof url === "string") player.__pyidmUrl = url;
        report();
        return orig.apply(this, arguments);
      }
    );
  }

  hookGlobal("dashjs", (dashjs) => {
    safeWrap(dashjs, "MediaPlayer", (origFactory) =>
      function () {
        const factory = origFactory.apply(this, arguments);
        safeWrap(factory, "create", (origCreate) =>
          function () {
            const player = origCreate.apply(this, arguments);
            patchDashPlayer(player);
            return player;
          }
        );
        return factory;
      }
    );
  });

  // ---------------------------------------------------------------- Shaka Player
  hookGlobal("shaka", (shaka) => {
    const proto = shaka && shaka.Player && shaka.Player.prototype;
    if (!proto) return;
    safeWrap(proto, "load", (orig) =>
      function (uri) {
        const media = typeof this.getMediaElement === "function" ? this.getMediaElement() : null;
        if (typeof uri === "string") reportSource("shaka", uri, media, null);
        return orig.apply(this, arguments);
      }
    );
  });

  // ---------------------------------------------------------------- SPA navigation
  let lastHref = location.href;
  function checkNavigation() {
    if (location.href !== lastHref) {
      const before = new URL(lastHref);
      lastHref = location.href;
      const after = new URL(lastHref);
      // Hash-only changes are not navigations to a different media page.
      if (before.pathname !== after.pathname || before.search !== after.search) send("navigate", { url: lastHref });
    }
  }
  for (const method of ["pushState", "replaceState"]) {
    safeWrap(history, method, (orig) =>
      function () {
        const r = orig.apply(this, arguments);
        setTimeout(checkNavigation, 0);
        return r;
      }
    );
  }
  window.addEventListener("popstate", () => setTimeout(checkNavigation, 0));

  // ---------------------------------------------------------------- probes
  const JW_TYPES = { hls: "application/x-mpegurl", m3u8: "application/x-mpegurl", dash: "application/dash+xml", mpd: "application/dash+xml", mp4: "video/mp4", webm: "video/webm", aac: "audio/aac", mp3: "audio/mpeg" };

  function probePlayers() {
    const players = [];
    try {
      if (window.videojs && typeof window.videojs.getPlayers === "function") {
        for (const p of Object.values(window.videojs.getPlayers() || {})) {
          if (!p || typeof p.el !== "function") continue;
          const media = p.el() && p.el().querySelector("video, audio");
          const list = typeof p.currentSources === "function" ? p.currentSources() : [{ src: p.currentSrc(), type: p.currentType() }];
          const sources = [];
          for (const s of list || []) {
            const url = abs(s && s.src);
            if (url) sources.push({ url, type: s.type || null, label: s.label || s.res || null });
          }
          const info = p.mediainfo || {};
          players.push({ lib: "video.js", ref: refFor(media), title: info.name || null, sources: sources.slice(0, MAX_SOURCES) });
        }
      }
    } catch (_err) {
      // ignore library errors
    }
    try {
      if (typeof window.jwplayer === "function") {
        for (const container of document.querySelectorAll(".jwplayer[id], [id^='jwplayer']")) {
          const p = window.jwplayer(container.id);
          if (!p || typeof p.getPlaylistItem !== "function") continue;
          const item = p.getPlaylistItem() || {};
          const media = typeof p.getContainer === "function" && p.getContainer() ? p.getContainer().querySelector("video, audio") : null;
          const sources = [];
          for (const s of item.sources || (item.file ? [{ file: item.file, type: item.type }] : [])) {
            const url = abs(s && s.file);
            if (!url) continue;
            const t = typeof s.type === "string" ? s.type.toLowerCase() : "";
            sources.push({ url, type: JW_TYPES[t] || (t.includes("/") ? t : null), label: s.label || null, width: s.width || null, height: s.height || null });
          }
          players.push({ lib: "jwplayer", ref: refFor(media), title: item.title || null, sources: sources.slice(0, MAX_SOURCES) });
        }
      }
    } catch (_err) {
      // ignore library errors
    }
    return { players };
  }

  function pickFormat(f) {
    return {
      itag: f.itag,
      url: typeof f.url === "string" ? f.url : undefined, // cipher-only formats deliberately omitted
      mimeType: f.mimeType,
      bitrate: f.bitrate,
      averageBitrate: f.averageBitrate,
      width: f.width,
      height: f.height,
      fps: f.fps,
      qualityLabel: f.qualityLabel,
      contentLength: f.contentLength,
      approxDurationMs: f.approxDurationMs,
      drmFamilies: f.drmFamilies,
    };
  }

  function probeYoutube(params) {
    let pr = null;
    try {
      const mp = document.getElementById("movie_player");
      if (mp && typeof mp.getPlayerResponse === "function") pr = mp.getPlayerResponse();
    } catch (_err) {
      pr = null;
    }
    const wanted = params && params.videoId;
    if (!pr || !pr.videoDetails || (wanted && pr.videoDetails.videoId !== wanted)) {
      pr = window.ytInitialPlayerResponse || null;
    }
    if (!pr || !pr.videoDetails) return null;
    const d = pr.videoDetails;
    const sd = pr.streamingData || {};
    return {
      playerResponse: {
        videoDetails: { videoId: d.videoId, title: d.title, lengthSeconds: d.lengthSeconds, isLive: d.isLive, isLiveContent: d.isLiveContent },
        streamingData: {
          formats: (sd.formats || []).map(pickFormat),
          adaptiveFormats: (sd.adaptiveFormats || []).map(pickFormat),
          hlsManifestUrl: sd.hlsManifestUrl,
          licenseInfos: sd.licenseInfos ? [true] : undefined,
        },
      },
    };
  }

  function probeVimeo() {
    let cfg = window.playerConfig || null;
    try {
      if (!cfg && window.vimeo && window.vimeo.clip_page_config && window.vimeo.clip_page_config.player) {
        cfg = window.vimeo.clip_page_config.player.config || null;
      }
    } catch (_err) {
      cfg = null;
    }
    if (!cfg || !cfg.request) return null;
    const files = cfg.request.files || {};
    return {
      config: {
        video: cfg.video ? { title: cfg.video.title, duration: cfg.video.duration, live_event: cfg.video.live_event } : {},
        request: {
          drm: Boolean(cfg.request.drm),
          files: {
            progressive: (files.progressive || []).map((p) => ({ url: p.url, mime: p.mime, width: p.width, height: p.height, fps: p.fps, quality: p.quality, profile: p.profile })),
            hls: files.hls ? { default_cdn: files.hls.default_cdn, cdns: files.hls.cdns, drm: Boolean(files.hls.drm) } : null,
          },
        },
      },
    };
  }

  const PROBES = { players: probePlayers, youtube: probeYoutube, vimeo: probeVimeo };

  document.addEventListener(FROM_EXTENSION, (e) => {
    let req;
    try {
      req = JSON.parse(e.detail);
    } catch (_err) {
      return;
    }
    if (!req || typeof req.id !== "string" || !Object.prototype.hasOwnProperty.call(PROBES, req.probe)) return;
    let data = null;
    try {
      data = PROBES[req.probe](req.params || {});
    } catch (_err) {
      data = null;
    }
    send("probe-result", { id: req.id, data });
  });
})();
