/**
 * PyIDM HLS / DASH manifest parser.
 * Pure text → metadata. No network access; the ManifestExtractor supplies the text.
 * DASH parsing needs a DOMParser (available in content scripts, not in MV3 service workers),
 * which is why manifest parsing now lives on the content side.
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});
  const U = PyIDM.utils;

  const MAX_VARIANTS = 64;
  // Key formats that mean real DRM (Widevine, PlayReady, FairPlay). AES-128 "identity" keys are clear-key and downloadable.
  const DRM_KEYFORMAT_RE = /(widevine|playready|streamingkeydelivery|edef8ba9|9a04f079|94ce86fb)/i;

  function parseAttributeList(str) {
    const attrs = {};
    const re = /([A-Z0-9-]+)=("([^"]*)"|[^,]*)/g;
    let m;
    while ((m = re.exec(str)) !== null) {
      attrs[m[1]] = m[3] !== undefined ? m[3] : m[2];
    }
    return attrs;
  }

  function resolveUrl(ref, base) {
    try {
      return new URL(ref, base).href;
    } catch (_err) {
      return null;
    }
  }

  function parseResolution(res) {
    const m = /^(\d+)x(\d+)$/i.exec(String(res || "").trim());
    return m ? { width: parseInt(m[1], 10), height: parseInt(m[2], 10) } : { width: null, height: null };
  }

  /**
   * @returns {{kind:"master"|"media"|"invalid", variants:Array, audio:Array, isDrm:boolean,
   *            isLive:boolean, durationSec:?number, error?:string}}
   */
  function parseHls(text, baseUrl) {
    const result = { kind: "invalid", variants: [], audio: [], isDrm: false, isLive: false, durationSec: null };
    if (typeof text !== "string" || !/^﻿?#EXTM3U/.test(text.trimStart())) {
      result.error = "not-an-m3u8";
      return result;
    }

    const lines = text.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
    let pendingStreamInf = null;
    let duration = 0;
    let hasSegments = false;
    let hasEndList = false;
    let drmKeys = 0;
    let clearKeys = 0;

    for (const line of lines) {
      if (line.startsWith("#EXT-X-STREAM-INF:")) {
        pendingStreamInf = parseAttributeList(line.slice(18));
        continue;
      }
      if (line.startsWith("#EXT-X-I-FRAME-STREAM-INF:")) {
        continue; // trick-play playlists are never download options
      }
      if (line.startsWith("#EXT-X-MEDIA:")) {
        const a = parseAttributeList(line.slice(13));
        if (a.TYPE === "AUDIO" && a.URI) {
          const url = resolveUrl(a.URI, baseUrl);
          if (url) {
            result.audio.push({
              url,
              groupId: a["GROUP-ID"] || "",
              name: U.sanitizeText(a.NAME || "", 40),
              language: U.sanitizeText(a.LANGUAGE || "", 16),
              isDefault: a.DEFAULT === "YES",
              channels: a.CHANNELS ? parseInt(a.CHANNELS, 10) || null : null,
            });
          }
        }
        continue;
      }
      if (line.startsWith("#EXT-X-KEY:") || line.startsWith("#EXT-X-SESSION-KEY:")) {
        const a = parseAttributeList(line.slice(line.indexOf(":") + 1));
        const method = (a.METHOD || "").toUpperCase();
        if (method === "NONE") continue;
        const keyFormat = a.KEYFORMAT || "identity";
        if ((method.startsWith("SAMPLE-AES") && keyFormat !== "identity") || DRM_KEYFORMAT_RE.test(keyFormat) || /^skd:/i.test(a.URI || "")) {
          drmKeys++;
        } else {
          clearKeys++;
        }
        continue;
      }
      if (line.startsWith("#EXTINF:")) {
        hasSegments = true;
        const d = parseFloat(line.slice(8));
        if (Number.isFinite(d) && d > 0) duration += d;
        continue;
      }
      if (line === "#EXT-X-ENDLIST") {
        hasEndList = true;
        continue;
      }
      if (line.startsWith("#")) continue;

      // URI line
      if (pendingStreamInf) {
        const a = pendingStreamInf;
        pendingStreamInf = null;
        if (result.variants.length >= MAX_VARIANTS) continue;
        const url = resolveUrl(line, baseUrl);
        if (!url) continue;
        const { width, height } = parseResolution(a.RESOLUTION);
        const codecs = a.CODECS || null;
        const cls = U.classifyCodecs(codecs);
        result.variants.push({
          url,
          width,
          height,
          bandwidth: U.toPositiveInt(a.BANDWIDTH),
          averageBandwidth: U.toPositiveInt(a["AVERAGE-BANDWIDTH"]),
          codecs,
          frameRate: U.toPositiveNumber(a["FRAME-RATE"]),
          audioGroup: a.AUDIO || null,
          // Audio-only variant: only audio codecs declared, or no resolution and audio-only codecs.
          audioOnly: cls.known ? cls.hasAudio && !cls.hasVideo : false,
        });
      }
    }

    result.isDrm = drmKeys > 0 && clearKeys === 0;
    if (result.variants.length > 0) {
      result.kind = "master";
      // A variant whose audio group has a separate URI rendition carries video only.
      for (const v of result.variants) {
        const groupAudio = v.audioGroup ? result.audio.filter((r) => r.groupId === v.audioGroup) : [];
        const companion = groupAudio.find((r) => r.isDefault) || groupAudio[0] || null;
        v.companionAudio = companion ? companion.url : null;
        if (v.audioOnly) v.resourceType = "audio";
        else if (companion) v.resourceType = "video";
        else v.resourceType = "combined";
      }
    } else if (hasSegments) {
      result.kind = "media";
      result.isLive = !hasEndList;
      result.durationSec = duration > 0 ? Math.round(duration * 10) / 10 : null;
    } else {
      result.error = "no-variants-or-segments";
    }
    return result;
  }

  /** ISO-8601 duration (PT1H2M3.5S) → seconds. */
  function parseIsoDuration(value) {
    if (!value || typeof value !== "string") return null;
    const m = /^P(?:(\d+(?:\.\d+)?)D)?(?:T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?)?$/.exec(value.trim());
    if (!m) return null;
    const [, d, h, min, s] = m.map((x) => (x ? parseFloat(x) : 0));
    const total = d * 86400 + h * 3600 + min * 60 + s;
    return total > 0 ? total : null;
  }

  function childrenByName(el, name) {
    const out = [];
    if (!el || !el.children) return out;
    for (const c of el.children) {
      if ((c.localName || c.nodeName) === name) out.push(c);
    }
    return out;
  }

  function firstChildText(el, name) {
    const c = childrenByName(el, name)[0];
    return c && c.textContent ? c.textContent.trim() : null;
  }

  function attr(el, name) {
    return el && typeof el.getAttribute === "function" ? el.getAttribute(name) : null;
  }

  /**
   * @param {string} text  MPD XML
   * @param {string} baseUrl  URL the MPD was fetched from
   * @param {Function} [DOMParserCtor]
   * @returns {{kind:"mpd"|"invalid", representations:Array, isLive:boolean, durationSec:?number, isDrm:boolean, error?:string}}
   */
  function parseDash(text, baseUrl, DOMParserCtor) {
    const result = { kind: "invalid", representations: [], isLive: false, durationSec: null, isDrm: false };
    const Parser = DOMParserCtor || root.DOMParser;
    if (typeof text !== "string" || !/<MPD[\s>]/.test(text)) {
      result.error = "not-an-mpd";
      return result;
    }
    if (typeof Parser !== "function") {
      result.error = "no-xml-parser";
      return result;
    }

    let xml;
    try {
      xml = new Parser().parseFromString(text, "application/xml");
    } catch (_err) {
      result.error = "xml-parse-failed";
      return result;
    }
    const mpd = xml && xml.documentElement;
    if (!mpd || (mpd.localName || mpd.nodeName) !== "MPD") {
      result.error = "xml-parse-failed";
      return result;
    }

    result.isLive = attr(mpd, "type") === "dynamic";
    result.durationSec = parseIsoDuration(attr(mpd, "mediaPresentationDuration"));
    const mpdBase = resolveUrl(firstChildText(mpd, "BaseURL") || "", baseUrl) || baseUrl;

    const periods = childrenByName(mpd, "Period");
    // Only the first non-empty period is offered; multi-period ad insertion is skipped by design.
    for (const period of periods.slice(0, 1)) {
      const periodBase = resolveUrl(firstChildText(period, "BaseURL") || "", mpdBase) || mpdBase;
      for (const set of childrenByName(period, "AdaptationSet")) {
        const setBase = resolveUrl(firstChildText(set, "BaseURL") || "", periodBase) || periodBase;
        const setDrm = childrenByName(set, "ContentProtection").length > 0;
        const setMime = attr(set, "mimeType") || "";
        const setContentType = attr(set, "contentType") || "";
        const setCodecs = attr(set, "codecs");
        const setHasTemplate = childrenByName(set, "SegmentTemplate").length > 0 || childrenByName(set, "SegmentList").length > 0;

        for (const rep of childrenByName(set, "Representation")) {
          if (result.representations.length >= MAX_VARIANTS) break;
          const mimeType = attr(rep, "mimeType") || setMime;
          const codecs = attr(rep, "codecs") || setCodecs;
          const kind = (setContentType || (mimeType || "").split("/")[0] || "").toLowerCase();
          if (kind === "text" || kind === "image" || /^(wvtt|stpp|ttml)/i.test(codecs || "")) continue;
          if (kind !== "video" && kind !== "audio") continue;

          const repBaseText = firstChildText(rep, "BaseURL");
          const repHasSegments =
            setHasTemplate || childrenByName(rep, "SegmentTemplate").length > 0 || childrenByName(rep, "SegmentList").length > 0;
          const directUrl = repBaseText && !repHasSegments ? resolveUrl(repBaseText, setBase) : null;
          const isDrm = setDrm || childrenByName(rep, "ContentProtection").length > 0;

          result.representations.push({
            id: attr(rep, "id") || `${result.representations.length}`,
            contentType: kind,
            mimeType: mimeType || null,
            codecs: codecs || null,
            width: U.toPositiveInt(attr(rep, "width") || attr(set, "width")),
            height: U.toPositiveInt(attr(rep, "height") || attr(set, "height")),
            bandwidth: U.toPositiveInt(attr(rep, "bandwidth")),
            frameRate: parseFrameRate(attr(rep, "frameRate") || attr(set, "frameRate")),
            language: U.sanitizeText(attr(set, "lang") || "", 16),
            directUrl,
            isDrm,
          });
        }
      }
    }

    result.isDrm = result.representations.length > 0 && result.representations.every((r) => r.isDrm);
    result.kind = result.representations.length > 0 ? "mpd" : "invalid";
    if (result.kind === "invalid") result.error = "no-representations";
    return result;
  }

  function parseFrameRate(value) {
    if (!value) return null;
    const m = /^(\d+)(?:\/(\d+))?$/.exec(String(value).trim());
    if (!m) return null;
    const fps = m[2] ? parseInt(m[1], 10) / parseInt(m[2], 10) : parseInt(m[1], 10);
    return Number.isFinite(fps) && fps > 0 ? Math.round(fps * 100) / 100 : null;
  }

  function looksLikeManifest(text) {
    if (typeof text !== "string") return null;
    const head = text.trimStart().slice(0, 512);
    if (/^﻿?#EXTM3U/.test(head)) return "HLS";
    if (/<MPD[\s>]/.test(text.slice(0, 4096))) return "DASH";
    return null;
  }

  const manifestParser = { parseHls, parseDash, parseIsoDuration, parseAttributeList, looksLikeManifest };
  PyIDM.manifestParser = manifestParser;
  if (typeof module !== "undefined" && module.exports) module.exports = manifestParser;
})(typeof globalThis !== "undefined" ? globalThis : window);
