/**
 * ManifestExtractor — expands HLS / DASH manifest candidates (found by ANY extractor) into one
 * candidate per real rendition, with resolution, bitrate, codecs, audio/video separation,
 * DRM detection, live flag and (for VOD) an estimated size.
 *
 * Text is fetched by the background (extension origin, page cookies) via FETCH_MANIFEST; parsing
 * happens here because DASH needs DOMParser, which MV3 service workers lack.
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});
  const C = PyIDM.contracts;
  const P = PyIDM.manifestParser;

  const MAX_CONCURRENT = 2;
  const CACHE_TTL_MS = 5 * 60 * 1000;
  const FAILED_RETRY_MS = 30 * 1000;

  class ManifestExtractor extends C.BaseExtractor {
    constructor() {
      super("manifest");
      this._cache = new Map(); // url -> { status, result, at, durationSec }
      this._queue = [];
      this._inflight = new Set();
      this._emittedOwner = new Map(); // rootKey -> playerId used for the last emission
      this._childUrls = new Set(); // variant playlist URLs we already know as children
    }

    start(ctx) {
      super.start(ctx);
      this.own(ctx.on("candidates-changed", () => this._review()));
      this.own(
        ctx.on("navigate", () => {
          this._emittedOwner.clear();
          if (this.ctx) this.ctx.retractWhere(() => true);
        })
      );
      this.own(ctx.on("player-reset", () => this._emittedOwner.clear()));
      this._review();
    }

    scan() {
      this._review();
    }

    _rootCandidates() {
      const roots = new Map();
      for (const c of this.ctx.candidates((x) => (x.mediaType === "HLS" || x.mediaType === "DASH") && !x.variantId)) {
        if (c.discoveryMethod === "manifest") continue; // our own output
        if (this._childUrls.has(c.url)) continue; // a variant playlist already described by its master
        const key = C.identityKey(c);
        const prev = roots.get(key);
        // Prefer an observation that names a concrete player.
        if (!prev || (prev.playerId === C.UNASSIGNED_PLAYER && c.playerId !== C.UNASSIGNED_PLAYER)) roots.set(key, c);
      }
      return Array.from(roots.values());
    }

    _review() {
      if (!this.ctx) return;
      const now = this.ctx.now();
      for (const rootCand of this._rootCandidates()) {
        const entry = this._cache.get(rootCand.url);
        if (entry && entry.status === "ok" && now - entry.at < CACHE_TTL_MS) {
          const key = C.identityKey(rootCand);
          if (this._emittedOwner.get(key) !== rootCand.playerId) this._emitFor(rootCand, entry);
          continue;
        }
        if (entry && entry.status === "failed" && now - entry.at < FAILED_RETRY_MS) continue;
        if (this._inflight.has(rootCand.url) || this._queue.some((q) => q.url === rootCand.url)) continue;
        this._queue.push(rootCand);
      }
      this._pump();
    }

    _pump() {
      while (this.ctx && this._inflight.size < MAX_CONCURRENT && this._queue.length) {
        const rootCand = this._queue.shift();
        this._inflight.add(rootCand.url);
        this._process(rootCand)
          .catch((err) => this.ctx && this.ctx.log("warn", "manifest processing failed", err))
          .finally(() => {
            this._inflight.delete(rootCand.url);
            this._pump();
          });
      }
    }

    async _fetchText(url) {
      const r = await this.ctx.services.channel.send({ action: "FETCH_MANIFEST", url }, 12000);
      if (!r.ok || !r.response || !r.response.ok || typeof r.response.text !== "string") return null;
      return { text: r.response.text, finalUrl: r.response.finalUrl || url };
    }

    async _process(rootCand) {
      const fetched = await this._fetchText(rootCand.url);
      if (!this.ctx) return;
      if (!fetched) {
        this._cache.set(rootCand.url, { status: "failed", at: this.ctx.now() });
        return;
      }
      const type = P.looksLikeManifest(fetched.text);
      let result;
      if (type === "HLS") result = P.parseHls(fetched.text, fetched.finalUrl);
      else if (type === "DASH") result = P.parseDash(fetched.text, fetched.finalUrl, this.ctx.window.DOMParser);
      else result = { kind: "invalid" };

      if (result.kind === "invalid") {
        this._cache.set(rootCand.url, { status: "failed", at: this.ctx.now() });
        return;
      }

      const entry = { status: "ok", type, result, at: this.ctx.now(), durationSec: result.durationSec || null };

      // HLS master: read one variant playlist for duration / live / key info (size estimates).
      if (type === "HLS" && result.kind === "master" && result.variants.length) {
        // S8A: Probe a representative variant (highest bandwidth) for metadata.
        const representative = result.variants.slice().sort((a, b) => (b.bandwidth || 0) - (a.bandwidth || 0))[0];
        const probe = await this._fetchText(representative.url);
        if (!this.ctx) return;
        if (probe) {
          const media = P.parseHls(probe.text, probe.finalUrl);
          if (media.kind === "media") {
            entry.durationSec = media.durationSec;
            entry.isLive = media.isLive;
            // S8A: Master DRM is true only if the representative variant is also DRM.
            entry.isDrm = result.isDrm || media.isDrm;
          }
        }
      }
      this._cache.set(rootCand.url, entry);
      this._emitFor(rootCand, entry);
    }

    _estimate(bitrate, durationSec, isLive) {
      if (!bitrate || !durationSec || isLive) return null;
      return Math.round((bitrate * durationSec) / 8);
    }

    _emitFor(rootCand, entry) {
      if (!this.ctx) return;
      const rootKey = C.identityKey(rootCand);
      const owner = rootCand.playerId;
      // S8A: Scope emission by both player AND root to prevent crosstalk in multi-player pages.
      const scope = `root:${owner}:${rootKey}`;
      const base = {
        playerId: owner,
        discoveryMethod: "manifest",
        verified: true,
        observedAt: rootCand.observedAt,
        parentKey: rootKey,
      };
      const out = [];
      const { type, result } = entry;

      if (type === "HLS" && result.kind === "master") {
        // S8A: Root DRM propagates only if ALL observations agree, or it's a known-locked site.
        const masterDrm = Boolean(entry.isDrm || result.isDrm);
        for (const v of result.variants) {
          this._childUrls.add(v.url);
          const bitrate = v.averageBandwidth || v.bandwidth;
          out.push(
            Object.assign({}, base, {
              source: "hls",
              url: v.url,
              mediaType: "HLS",
              width: v.width,
              height: v.height,
              bitrate,
              codecs: v.codecs,
              frameRate: v.frameRate,
              resourceType: v.resourceType,
              companionAudioUrl: v.companionAudio,
              // S8A: Per-variant DRM fallback to master DRM.
              isDrm: v.isDrm !== undefined ? v.isDrm : masterDrm,
              isLive: Boolean(entry.isLive),
              durationSec: entry.durationSec,
              sizeBytes: this._estimate(v.bandwidth, entry.durationSec, entry.isLive),
              sizeIsEstimate: true,
              supersedes: rootKey,
              variant: { kind: "hls-variant", master_url: rootCand.url, bandwidth: v.bandwidth, audio_group: v.audioGroup },
            })
          );
        }
        const seenAudio = new Set();
        for (const a of result.audio) {
          if (seenAudio.has(a.url)) continue;
          seenAudio.add(a.url);
          this._childUrls.add(a.url);
          out.push(
            Object.assign({}, base, {
              source: "hls",
              url: a.url,
              mediaType: "HLS",
              resourceType: "audio",
              qualityHint: a.name || a.language || null,
              isDrm: masterDrm,
              isLive: Boolean(entry.isLive),
              durationSec: entry.durationSec,
              variant: { kind: "hls-audio", master_url: rootCand.url, group_id: a.groupId, language: a.language },
            })
          );
        }
      } else if (type === "HLS" && result.kind === "media") {
        out.push({
          source: "hls",
          playerId: owner,
          url: rootCand.url,
          mediaType: "HLS",
          discoveryMethod: "manifest",
          verified: true,
          observedAt: rootCand.observedAt,
          isDrm: result.isDrm,
          isLive: result.isLive,
          durationSec: result.durationSec,
          resourceType: rootCand.resourceType,
        });
      } else if (type === "DASH") {
        const reps = result.representations;
        const audioReps = reps.filter((r) => r.contentType === "audio" && !r.directUrl);
        const bestAudio = audioReps.slice().sort((a, b) => (b.bandwidth || 0) - (a.bandwidth || 0))[0] || null;
        for (const r of reps) {
          const isAudio = r.contentType === "audio";
          const common = {
            width: r.width,
            height: r.height,
            bitrate: r.bandwidth,
            codecs: r.codecs,
            mimeType: r.mimeType,
            frameRate: r.frameRate,
            resourceType: isAudio ? "audio" : "video",
            isDrm: r.isDrm,
            isLive: result.isLive,
            durationSec: result.durationSec,
            sizeBytes: this._estimate(r.bandwidth, result.durationSec, result.isLive),
            sizeIsEstimate: true,
            qualityHint: isAudio && r.language ? r.language : null,
          };
          if (r.directUrl) {
            out.push(Object.assign({}, base, common, { source: "dash", url: r.directUrl, mediaType: "PROGRESSIVE", supersedes: rootKey }));
          } else {
            out.push(
              Object.assign({}, base, common, {
                source: "dash",
                url: rootCand.url,
                variantId: `rep:${r.id}`,
                mediaType: "DASH",
                supersedes: rootKey,
                companionAudioUrl: !isAudio && bestAudio ? rootCand.url : null,
                variant: {
                  kind: "dash-representation",
                  mpd_url: rootCand.url,
                  representation_id: r.id,
                  audio_representation_id: !isAudio && bestAudio ? bestAudio.id : null,
                },
              })
            );
          }
        }
      }

      this._emittedOwner.set(rootKey, owner);
      this.ctx.replace(scope, out);
    }
  }

  PyIDM.ManifestExtractor = ManifestExtractor;
  if (typeof module !== "undefined" && module.exports) module.exports = { ManifestExtractor };
})(typeof globalThis !== "undefined" ? globalThis : window);
