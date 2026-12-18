/**
 * PyIDM DiscoveryCoordinator.
 *
 * Depends ONLY on the IExtractor contract (id/start/stop/scan) and on an ExtractorContext it builds
 * for each extractor. It never imports or special-cases concrete extractors.
 *
 * Pipeline (re-run, debounced, whenever any extractor emits):
 *   candidate stores → group by identity → merge observations → supersede masters
 *   → associate with players → validate → MediaOption → dedupe (format-safe) → sort
 *   → status (waiting/ready/unsupported) → publish "options" to the OverlayManager.
 *
 * Outward events:
 *   "player-added" (player) · "player-removed" (player) · "options" (player, options, status)
 *   "extractor-error" (extractorId, phase, error)
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});
  const U = PyIDM.utils;
  const C = PyIDM.contracts;
  const N = PyIDM.normalizer;

  const DEFAULTS = Object.freeze({
    publishDelayMs: 40,
    scanCooldownMs: 1200,
    unsupportedGraceMs: 10000,
    associationToleranceMs: 1500,
  });

  class DiscoveryCoordinator extends U.Emitter {
    /**
     * @param {Object} opts
     * @param {Document} opts.document
     * @param {Window} opts.window
     * @param {PlayerRegistry} opts.registry
     * @param {TitleResolver} opts.titleResolver
     * @param {Object} [opts.services]  shared services handed to every extractor (channel, bridge…)
     */
    constructor(opts = {}) {
      super();
      this.doc = opts.document;
      this.win = opts.window || root;
      this.registry = opts.registry;
      this.titleResolver = opts.titleResolver;
      this.services = Object.assign({}, opts.services || {});
      this.now = typeof opts.now === "function" ? opts.now : () => Date.now();
      this.config = Object.assign({}, DEFAULTS, opts.config || {});
      this.log = typeof opts.log === "function" ? opts.log : () => {};

      this._extractors = new Map(); // id -> { extractor, state, errors, ctxEvents unsubscribers }
      this._stores = new Map(); // extractorId -> Map<scope, Map<key, candidate>>
      this._ctxEvents = new U.Emitter();
      this._published = new Map(); // playerId -> signature
      this._lastResults = new Map(); // playerId -> {options, status}
      this._revision = 0;
      this._announcedRevision = -1;
      this._publishTimer = null;
      this._graceTimers = new Map();
      this._lastScanAt = 0;
      this._scanSeq = 0;
      this._activeScans = 0;
      this._navCutoff = 0;
      this._frame = { frameId: -1, parentFrameId: -1, isTop: this._computeIsTop(), tabTitle: "", tabUrl: "" };
      this._running = false;
      this._registryUnsubs = [];
    }

    _computeIsTop() {
      try {
        return this.win.self === this.win.top;
      } catch (_err) {
        return false;
      }
    }

    // ---------------------------------------------------------------- lifecycle

    register(extractor) {
      if (!C.isExtractor(extractor)) throw new TypeError("DiscoveryCoordinator.register: object does not implement IExtractor");
      if (this._extractors.has(extractor.id)) throw new Error(`Extractor "${extractor.id}" already registered`);
      this._extractors.set(extractor.id, { extractor, state: "idle", errors: [], unsubs: [] });
      this._stores.set(extractor.id, new Map());
      if (this._running) this._startOne(extractor.id);
      return this;
    }

    start() {
      if (this._running) return;
      this._running = true;
      this._registryUnsubs.push(
        this.registry.on("added", (p) => {
          this._ctxEvents.emit("player-added", p);
          this.emit("player-added", p);
          this._schedulePublish();
        }),
        this.registry.on("removed", (p) => {
          this._purgePlayer(p.id);
          this._published.delete(p.id);
          this._lastResults.delete(p.id);
          this._clearGraceTimer(p.id);
          this._ctxEvents.emit("player-removed", p);
          this.emit("player-removed", p);
          this._schedulePublish();
        }),
        this.registry.on("reset", (p, reason) => {
          // Stale candidates (pre-roll ad, previous SPA video) must never leak into the new feature.
          this._purgePlayer(p.id);
          this._clearGraceTimer(p.id);
          this._ctxEvents.emit("player-reset", p, reason);
          this._schedulePublish();
        }),
        this.registry.on("changed", () => this._schedulePublish())
      );
      for (const id of this._extractors.keys()) this._startOne(id);
    }

    stop() {
      if (!this._running) return;
      this._running = false;
      for (const id of this._extractors.keys()) this._stopOne(id);
      for (const u of this._registryUnsubs.splice(0)) u();
      clearTimeout(this._publishTimer);
      this._publishTimer = null;
      for (const id of Array.from(this._graceTimers.keys())) this._clearGraceTimer(id);
      this._ctxEvents.clear();
    }

    _startOne(id) {
      const entry = this._extractors.get(id);
      if (!entry || entry.state === "running") return;
      const ctx = this._createContext(id);
      entry.state = "running";
      this._guard(id, "start", () => entry.extractor.start(ctx));
    }

    _stopOne(id) {
      const entry = this._extractors.get(id);
      if (!entry || entry.state === "stopped") return;
      for (const u of entry.unsubs.splice(0)) u();
      this._guard(id, "stop", () => entry.extractor.stop());
      entry.state = "stopped";
      this._stores.set(id, new Map());
      this._revision++;
      this._schedulePublish();
    }

    /** Run extractor code with error isolation; async rejections are caught too. */
    _guard(id, phase, fn) {
      const fail = (err) => {
        const entry = this._extractors.get(id);
        if (entry) {
          entry.errors.push({ phase, message: String((err && err.message) || err), at: this.now() });
          if (entry.errors.length > 20) entry.errors.shift();
          if (phase === "start") entry.state = "failed";
        }
        this.log("warn", `extractor ${id} failed during ${phase}`, err);
        this.emit("extractor-error", id, phase, err);
      };
      try {
        const result = fn();
        if (result && typeof result.then === "function") result.then(null, fail);
        return result;
      } catch (err) {
        fail(err);
        return undefined;
      }
    }

    // ---------------------------------------------------------------- extractor context

    _createContext(id) {
      const self = this;
      const entry = this._extractors.get(id);
      const baseHref = () => (this.doc && this.doc.baseURI) || (this.win.location && this.win.location.href) || undefined;
      const prepare = (raw) => {
        const c = C.createCandidate(raw, baseHref());
        if (!c) return null;
        if (c.frameId < 0) c.frameId = self._frame.frameId;
        return c;
      };
      const storeOf = () => self._stores.get(id);
      const isLive = () => entry.state === "running";

      return {
        id,
        document: this.doc,
        window: this.win,
        registry: this.registry,
        titleResolver: this.titleResolver,
        services: this.services,
        now: this.now,
        get frame() {
          return Object.assign({}, self._frame);
        },
        /** Upsert candidates into a scope. Returns number accepted. */
        emit(candidates, scope = "default") {
          if (!isLive()) return 0;
          const store = storeOf();
          if (!store.has(scope)) store.set(scope, new Map());
          const bucket = store.get(scope);
          let accepted = 0;
          for (const raw of [].concat(candidates || [])) {
            const c = prepare(raw);
            if (!c) continue;
            bucket.set(C.identityKey(c), c);
            accepted++;
          }
          if (accepted) self._touch();
          return accepted;
        },
        /** Replace an entire scope (sources that disappeared vanish). */
        replace(scope, candidates) {
          if (!isLive()) return 0;
          const bucket = new Map();
          for (const raw of [].concat(candidates || [])) {
            const c = prepare(raw);
            if (c) bucket.set(C.identityKey(c), c);
          }
          const store = storeOf();
          const before = store.get(scope);
          if (bucket.size === 0) store.delete(scope);
          else store.set(scope, bucket);
          if (bucket.size || (before && before.size)) self._touch();
          return bucket.size;
        },
        retract(scope) {
          const store = storeOf();
          if (store && store.delete(scope)) self._touch();
        },
        retractWhere(predicate) {
          const store = storeOf();
          if (!store) return;
          let changed = false;
          for (const bucket of store.values()) {
            for (const [k, c] of bucket) {
              if (predicate(c)) {
                bucket.delete(k);
                changed = true;
              }
            }
          }
          if (changed) self._touch();
        },
        /** Own candidates (copies). */
        own() {
          const out = [];
          for (const bucket of storeOf().values()) for (const c of bucket.values()) out.push(Object.assign({}, c));
          return out;
        },
        /** All candidates from all extractors (copies, read-only snapshot). */
        candidates(filter) {
          return self._allCandidates().filter((c) => !filter || filter(c)).map((c) => Object.assign({}, c));
        },
        /** Subscribe to coordinator events; auto-released when the extractor stops. */
        on(event, handler) {
          const unsub = self._ctxEvents.on(event, (...args) => {
            if (!isLive()) return;
            self._guard(id, `event:${event}`, () => handler(...args));
          });
          entry.unsubs.push(unsub);
          return unsub;
        },
        setFrameContext(partial) {
          self.setFrameContext(partial);
        },
        requestScan(reason) {
          self.requestScan(reason);
        },
        notifyNavigation(url) {
          self.notifyNavigation(url);
        },
        log(level, ...args) {
          self.log(level, `[${id}]`, ...args);
        },
      };
    }

    // ---------------------------------------------------------------- public controls

    requestScan(reason = "manual", { force = false } = {}) {
      if (!this._running) return Promise.resolve();
      const t = this.now();
      if (!force && t - this._lastScanAt < this.config.scanCooldownMs) return Promise.resolve();
      this._lastScanAt = t;
      const seq = ++this._scanSeq;
      this._activeScans += 1;
      this._schedulePublish();

      const pending = [];
      for (const [id, entry] of this._extractors) {
        if (entry.state === "running") {
          const res = this._guard(id, "scan", () => entry.extractor.scan(reason));
          if (res && typeof res.then === "function") pending.push(res);
        }
      }
      return Promise.allSettled(pending).then(() => {
        if (this._activeScans > 0) this._activeScans -= 1;
        if (seq === this._scanSeq && this._running) {
          this._schedulePublish();
        }
      });
    }

    notifyNavigation(url) {
      this._navCutoff = this.now();
      this._ctxEvents.emit("navigate", url || "");
      this._touch();
    }

    setFrameContext(partial) {
      if (!partial || typeof partial !== "object") return;
      const next = Object.assign({}, this._frame);
      if (Number.isInteger(partial.frameId)) next.frameId = partial.frameId;
      if (Number.isInteger(partial.parentFrameId)) next.parentFrameId = partial.parentFrameId;
      if (typeof partial.isTop === "boolean") next.isTop = partial.isTop;
      if (typeof partial.tabTitle === "string") next.tabTitle = partial.tabTitle;
      if (typeof partial.tabUrl === "string") next.tabUrl = partial.tabUrl;
      this._frame = next;
      this._ctxEvents.emit("frame-context", Object.assign({}, next));
      this._touch();
    }

    getFrameContext() {
      return Object.assign({}, this._frame);
    }

    getResult(playerId) {
      return this._lastResults.get(playerId) || { options: [], status: { state: C.DISCOVERY_STATES.WAITING, reason: "" } };
    }

    /** Synchronously run the pipeline (tests / immediate refresh). */
    flush() {
      clearTimeout(this._publishTimer);
      this._publishTimer = null;
      this._publish();
    }

    getDiagnostics() {
      const extractors = {};
      for (const [id, e] of this._extractors) {
        let count = 0;
        for (const b of this._stores.get(id).values()) count += b.size;
        extractors[id] = { state: e.state, candidates: count, errors: e.errors.slice(-5) };
      }
      return { frame: this.getFrameContext(), players: this.registry.list().map((p) => p.id), extractors };
    }

    // ---------------------------------------------------------------- internals

    _touch() {
      this._revision++;
      this._schedulePublish();
    }

    _schedulePublish() {
      if (!this._running || this._publishTimer) return;
      this._publishTimer = setTimeout(() => {
        this._publishTimer = null;
        this._publish();
      }, this.config.publishDelayMs);
    }

    _purgePlayer(playerId) {
      let changed = false;
      for (const store of this._stores.values()) {
        for (const bucket of store.values()) {
          for (const [k, c] of bucket) {
            if (c.playerId === playerId) {
              bucket.delete(k);
              changed = true;
            }
          }
        }
      }
      if (changed) this._revision++;
    }

    _allCandidates() {
      const out = [];
      for (const store of this._stores.values()) {
        for (const bucket of store.values()) for (const c of bucket.values()) out.push(c);
      }
      return out;
    }

    _publish() {
      if (!this._running) return;
      const players = this.registry.list();
      const groups = new Map();
      for (const c of this._allCandidates()) {
        const key = C.identityKey(c);
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push(c);
      }

      // 1. Merge observations of the same media.
      const merged = new Map();
      for (const [key, observations] of groups) {
        const m = N.mergeObservations(observations);
        // Ownership: the highest-priority observation that names a concrete player wins.
        const owner = observations
          .filter((o) => o.playerId !== C.UNASSIGNED_PLAYER)
          .sort((a, b) => (N.METHOD_PRIORITY[b.discoveryMethod] || 0) - (N.METHOD_PRIORITY[a.discoveryMethod] || 0))[0];
        m.playerId = owner ? owner.playerId : C.UNASSIGNED_PLAYER;
        merged.set(key, m);
      }

      // 2. Masters superseded by their parsed variants disappear.
      for (const m of merged.values()) {
        if (m.supersedes && merged.has(m.supersedes)) merged.get(m.supersedes)._superseded = true;
      }

      // 3. Associate with players.
      const infos = new Map(players.map((p) => [p.id, this.registry.describe(p)]));
      const resolved = new Map();
      const resolve = (m, depth = 0) => {
        const key = C.identityKey(m);
        if (resolved.has(key)) return resolved.get(key);
        resolved.set(key, null); // cycle guard
        const p = this._associate(m, players, infos, merged, (parent) => (depth < 4 ? resolve(parent, depth + 1) : null));
        resolved.set(key, p);
        return p;
      };

      const perPlayer = new Map(players.map((p) => [p.id, []]));
      const pageUrls = this._pageUrls();
      for (const m of merged.values()) {
        if (m._superseded) continue;
        const player = resolve(m);
        if (!player) continue;

        // S4B: Explicitly owned candidates from advertisement/preview players are dropped here.
        if (!infos.get(player.id).eligible && m.playerId !== C.UNASSIGNED_PLAYER) continue;

        if (!N.validate(m, { pageUrls }).ok) continue;
        perPlayer.get(player.id).push(m);
      }

      // 4. Normalise, dedupe, sort, status, publish.
      for (const player of players) {
        const info = infos.get(player.id);
        // S4B: If player is ineligible, it gets zero options and an unsupported status.
        const options = info.eligible 
          ? N.sortOptions(
              N.dedupeOptions(
                perPlayer
                  .get(player.id)
                  .map((m) => N.toOption(m, { playerId: player.id, title: m.title || this._titleFor(player) }))
                  .filter(Boolean)
              )
            )
          : [];

        const status = this._statusFor(player, options, info);
        // S7B: Include variant and companion details in signature.
        const signature = JSON.stringify([
          status.state,
          status.reason,
          options.map((o) => [o.id, o.label, o.meta, o.filename, o.isDrm, o.resourceLabel, o.variant, o.companionAudioUrl]),
        ]);
        this._lastResults.set(player.id, { options, status });
        if (this._published.get(player.id) !== signature) {
          this._published.set(player.id, signature);
          this.emit("options", player, options, status);
        }
      }

      if (this._announcedRevision !== this._revision) {
        this._announcedRevision = this._revision;
        this._ctxEvents.emit("candidates-changed");
      }
    }

    _pageUrls() {
      const set = new Set();
      const add = (u) => {
        const c = U.canonicalUrl(u || "");
        if (c) set.add(c);
      };
      add(this.win.location && this.win.location.href);
      add(this._frame.tabUrl);
      return set;
    }

    _titleFor(player) {
      if (!this.titleResolver) return "";
      try {
        return this.titleResolver.resolve(player.element, null, this._frame);
      } catch (_err) {
        return "";
      }
    }

    /**
     * Candidate → player. Explicit ownership and URL identity are exact; everything else is heuristic
     * and deliberately conservative: ad hosts, ad-like/preview elements and observations made before a
     * player's last reset (or before an SPA navigation) never reach a main player.
     */
    _associate(m, players, infos, merged, resolveParent) {
      if (m.playerId !== C.UNASSIGNED_PLAYER) {
        const owner = this.registry.get(m.playerId);
        return owner || null;
      }
      const byUrl = this.registry.findByUrl(m.url);
      if (byUrl) return byUrl;

      if (m.parentKey && merged.has(m.parentKey)) {
        return resolveParent(merged.get(m.parentKey));
      }

      if (U.AD_URL_RE.test(m.url)) return null;

      const tol = this.config.associationToleranceMs;
      const observed = m.observedAt;
      if (observed !== null && this._navCutoff && observed < this._navCutoff - tol) return null;

      const isAudioCandidate = m.resourceType === C.RESOURCE_TYPES.AUDIO;
      const eligible = players.filter((p) => {
        if (p.kind === "audio" && !isAudioCandidate) return false;
        if (observed !== null && p.resetAt && observed < p.resetAt - tol) return false;
        return true;
      });
      if (eligible.length === 0) return null;

      const clean = eligible.filter((p) => {
        const info = infos.get(p.id);
        return info && !info.adLike && !info.preview;
      });
      const pool = clean.length ? clean : eligible;
      const score = (p) => {
        const info = infos.get(p.id) || {};
        return (info.playing ? 4e12 : 0) + (info.visible ? 2e12 : 0) + (p.kind === "video" ? 1e12 : 0) + (info.area || 0);
      };

      if (observed !== null) {
        // The player that most recently started loading before this request was made.
        const active = pool.filter((p) => (p.loadStartedAt || p.createdAt) <= observed + tol);
        if (active.length) {
          return active.sort((a, b) => (b.loadStartedAt || b.createdAt) - (a.loadStartedAt || a.createdAt) || score(b) - score(a))[0];
        }
      }
      return pool.slice().sort((a, b) => score(b) - score(a))[0];
    }

    _hasRecentExtractorErrors() {
      let hasError = false;
      for (const entry of this._extractors.values()) {
        if (entry.errors && entry.errors.length > 0) {
          hasError = true;
          break;
        }
      }
      return hasError;
    }

    _statusFor(player, options, info) {
      const S = C.DISCOVERY_STATES;
      if (!info.eligible) {
        return { state: S.UNSUPPORTED, reason: "Ineligible player (ad, preview or hidden)" };
      }

      const downloadable = options.filter((o) => !o.isDrm);
      const isScanning = this._activeScans > 0;
      if (downloadable.length) {
        this._clearGraceTimer(player.id);
        if (isScanning) {
          return { state: S.PARTIAL, reason: "Scanning for additional formats…" };
        }
        return { state: S.READY, reason: "" };
      }

      if (options.length && options.every((o) => o.isDrm)) {
        return { state: S.UNSUPPORTED, reason: "This stream is DRM-protected and can't be downloaded." };
      }
      if (player.signals.drm) {
        return { state: S.UNSUPPORTED, reason: "This media uses encrypted (DRM) playback and can't be downloaded." };
      }

      if (isScanning) {
        return { state: S.SCANNING, reason: "Scanning page and network for media…" };
      }

      if (this._hasRecentExtractorErrors() && options.length === 0) {
        return { state: S.ERROR, reason: "Media discovery encountered an error. Click to retry." };
      }

      if (player.usesBlob && player.startedPlayingAt) {
        const elapsed = this.now() - player.startedPlayingAt;
        if (elapsed >= this.config.unsupportedGraceMs) {
          return {
            state: S.UNSUPPORTED,
            reason: "This player streams through MediaSource without a downloadable manifest.",
          };
        }
        this._armGraceTimer(player, this.config.unsupportedGraceMs - elapsed);
      }

      return {
        state: S.WAITING,
        reason: player.startedPlayingAt ? "Detecting available formats…" : "Play the media to detect available formats.",
      };
    }

    _armGraceTimer(player, delay) {
      if (this._graceTimers.has(player.id)) return;
      const timer = setTimeout(() => {
        this._graceTimers.delete(player.id);
        this._schedulePublish();
      }, Math.max(50, delay + 20));
      this._graceTimers.set(player.id, timer);
    }

    _clearGraceTimer(playerId) {
      const t = this._graceTimers.get(playerId);
      if (t) clearTimeout(t);
      this._graceTimers.delete(playerId);
    }
  }

  DiscoveryCoordinator.DEFAULTS = DEFAULTS;
  PyIDM.DiscoveryCoordinator = DiscoveryCoordinator;
  if (typeof module !== "undefined" && module.exports) module.exports = { DiscoveryCoordinator };
})(typeof globalThis !== "undefined" ? globalThis : window);
