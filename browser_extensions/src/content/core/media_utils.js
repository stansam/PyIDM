/**
 * PyIDM media element helpers: eligibility, source URLs, geometry and ad/preview heuristics.
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});

  const AD_ELEMENT_RE = /(^|[\s_-])(ad|ads|advert|advertisement|adunit|ad-container|preroll|midroll|ima|vast|sponsor(ed)?)([\s_-]|$)/i;

  function isEligibleAudioElement(el) {
    if (!el || el.tagName !== "AUDIO") return false;
    if (!el.hasAttribute || !el.hasAttribute("controls")) return false;
    const directSrc = el.currentSrc || el.src || el.getAttribute("src");
    if (directSrc && directSrc.trim()) return true;
    if (typeof el.querySelector === "function" && el.querySelector("source[src]")) return true;
    return (typeof el.readyState === "number" && el.readyState > 0) || el.paused === false;
  }

  function isEligibleMediaElement(el) {
    if (!el || el.nodeType !== 1) return false;
    if (el.tagName === "VIDEO") return true;
    if (el.tagName === "AUDIO") return isEligibleAudioElement(el);
    return false;
  }

  /** Current source key, including blob: URLs (used for src-change detection, not for downloads). */
  function getSourceKey(el) {
    if (!el) return "";
    return el.currentSrc || el.src || (el.getAttribute && el.getAttribute("src")) || "";
  }

  function isBlobBacked(el) {
    const key = getSourceKey(el);
    return typeof key === "string" && /^(blob:|mediasource:)/i.test(key);
  }

  /** Non-blob URLs the element itself references (src / currentSrc / <source>). */
  function getMediaElementUrls(el) {
    const urls = new Set();
    if (!el) return urls;
    const push = (u) => {
      if (u && typeof u === "string" && !/^(blob:|data:|mediasource:)/i.test(u)) {
        try {
          const parsed = new URL(u, (el.ownerDocument && el.ownerDocument.baseURI) || undefined);
          parsed.hash = "";
          urls.add(parsed.href);
        } catch (_err) {
          // ignore malformed
        }
      }
    };
    push(el.currentSrc);
    push(el.src);
    push(el.getAttribute && el.getAttribute("src"));
    if (typeof el.querySelectorAll === "function") {
      for (const s of el.querySelectorAll("source")) {
        push(s.src || (s.getAttribute && s.getAttribute("src")));
      }
    }
    return urls;
  }

  function isLikelyPreviewLoop(el, rect) {
    if (!el || el.tagName !== "VIDEO") return false;
    if (rect && rect.width > 0 && (rect.width < 200 || rect.height < 140)) return true;
    if (el.muted && el.loop && typeof el.duration === "number" && el.duration > 0 && el.duration < 8) return true;
    return false;
  }

  /** Heuristic: the element (or a close ancestor) is labelled as an advertisement container. */
  function isAdLikeElement(el) {
    let node = el;
    for (let depth = 0; node && depth < 5; depth++) {
      if (node.nodeType === 1) {
        const id = node.id || "";
        const cls = typeof node.className === "string" ? node.className : "";
        const label = (node.getAttribute && (node.getAttribute("aria-label") || node.getAttribute("data-ad"))) || "";
        if (AD_ELEMENT_RE.test(id) || AD_ELEMENT_RE.test(cls) || /advert/i.test(label)) return true;
      }
      node = node.parentNode && node.parentNode.nodeType === 11 ? node.parentNode.host : node.parentNode;
    }
    return false;
  }

  function isMediaVisible(el, win, rect) {
    if (!el || !win) return false;
    const r = rect || el.getBoundingClientRect();
    const isAudio = el.tagName === "AUDIO";
    const minW = isAudio ? 40 : 120;
    const minH = isAudio ? 18 : 90;
    const vw = win.innerWidth || 0;
    const vh = win.innerHeight || 0;
    if (r.width < minW || r.height < minH) return false;
    if (r.bottom < 0 || r.top > vh || r.right < 0 || r.left > vw) return false;
    if (typeof win.getComputedStyle === "function") {
      const style = win.getComputedStyle(el);
      if (style.display === "none" || style.visibility === "hidden" || parseFloat(style.opacity) === 0) return false;
    }
    return true;
  }

  /** True when the element is attached to the document, including through open shadow roots. */
  function isMediaConnected(el, doc) {
    if (!el || !doc) return false;
    if (typeof el.isConnected === "boolean") return el.isConnected && el.ownerDocument === doc;
    if (doc.contains(el)) return true;
    let current = el;
    while (current && typeof current.getRootNode === "function") {
      const rootNode = current.getRootNode();
      if (!rootNode || rootNode === current) break;
      if (rootNode === doc) return true;
      if (!rootNode.host) break;
      if (doc.contains(rootNode.host)) return true;
      current = rootNode.host;
    }
    return false;
  }

  const mediaUtils = {
    isEligibleAudioElement,
    isEligibleMediaElement,
    getSourceKey,
    isBlobBacked,
    getMediaElementUrls,
    isLikelyPreviewLoop,
    isAdLikeElement,
    isMediaVisible,
    isMediaConnected,
  };

  PyIDM.mediaUtils = mediaUtils;
  if (typeof module !== "undefined" && module.exports) module.exports = mediaUtils;
})(typeof globalThis !== "undefined" ? globalThis : window);
