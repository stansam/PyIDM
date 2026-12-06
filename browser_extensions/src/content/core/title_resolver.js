/**
 * PyIDM title resolution for filenames.
 * Order: candidate title (authoritative extractor) → site-adapter providers → element attributes
 * → generic page metadata → top-level tab title (inside iframes) → document title → "Video"/"Audio".
 * Site-specific selectors live in site adapters, not here.
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});
  const U = PyIDM.utils;

  const GENERIC_SELECTORS = [
    "[data-video-title]",
    "meta[property='og:title']",
    "meta[name='twitter:title']",
    "article h1",
    "main h1",
    ".video-title",
    "h1",
  ];

  const SITE_SUFFIX_RE = /\s*[-–—|•:]\s*(YouTube|Vimeo|Twitch|Facebook|Twitter|X|Dailymotion|TikTok|Reddit|Instagram|Watch online|Video)\s*$/i;

  function cleanPageTitle(rawTitle) {
    if (!rawTitle) return "";
    let t = String(rawTitle).replace(/^\(\d+\)\s*/, ""); // "(3) Title" notification counters
    t = t.replace(SITE_SUFFIX_RE, "");
    t = t.replace(/^(Watch\s+|Video\s*[-–—:]\s*)/i, "");
    return U.sanitizeFilenameStem(t, 150);
  }

  class TitleResolver {
    constructor({ document: doc, window: win } = {}) {
      this.doc = doc;
      this.win = win;
      this.providers = [];
    }

    /** provider(element) → string|null; registered by site adapters. Returns an unregister function. */
    addProvider(provider) {
      if (typeof provider !== "function") return () => {};
      this.providers.push(provider);
      return () => {
        this.providers = this.providers.filter((p) => p !== provider);
      };
    }

    resolve(element, candidateTitle, frameContext) {
      const accept = (value) => {
        const cleaned = U.sanitizeFilenameStem(value, 150);
        return cleaned && cleaned.length > 1 ? cleaned : "";
      };

      let title = accept(candidateTitle);
      if (title) return title;

      for (const provider of this.providers) {
        try {
          title = accept(provider(element));
          if (title) return title;
        } catch (_err) {
          // adapter failures never break title resolution
        }
      }

      if (element && typeof element.getAttribute === "function") {
        title = accept(element.getAttribute("title") || element.getAttribute("aria-label") || element.getAttribute("data-title"));
        if (title) return title;
      }

      if (this.doc && typeof this.doc.querySelector === "function") {
        for (const sel of GENERIC_SELECTORS) {
          let el = null;
          try {
            el = this.doc.querySelector(sel);
          } catch (_err) {
            el = null;
          }
          if (!el) continue;
          const text = el.tagName === "META" ? el.getAttribute("content") : el.getAttribute("data-video-title") || el.textContent;
          title = accept(cleanPageTitle(text));
          if (title && title.length > 2) return title;
        }
      }

      const inIframe = this.win && this.win.self !== this.win.top;
      const tabTitle = frameContext && frameContext.tabTitle;
      if (inIframe && tabTitle) {
        title = accept(cleanPageTitle(tabTitle));
        if (title) return title;
      }

      title = accept(cleanPageTitle((this.doc && this.doc.title) || tabTitle || ""));
      if (title) return title;

      return element && element.tagName === "AUDIO" ? "Audio" : "Video";
    }
  }

  PyIDM.TitleResolver = TitleResolver;
  PyIDM.cleanPageTitle = cleanPageTitle;
  if (typeof module !== "undefined" && module.exports) module.exports = { TitleResolver, cleanPageTitle };
})(typeof globalThis !== "undefined" ? globalThis : window);
