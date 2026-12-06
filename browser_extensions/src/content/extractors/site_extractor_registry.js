/**
 * SiteExtractorRegistry — registers optional website-specific adapters and runs only those whose
 * matches(location) is true. To the coordinator it is just one more IExtractor; adapters never see
 * the coordinator, only a narrow AdapterContext.
 *
 * Adapter contract:
 *   {
 *     id: string,
 *     matches(location: Location|URL): boolean,
 *     extract(actx): Array<rawCandidate> | Promise<Array<rawCandidate>>,   // full current set
 *     getTitle?(element): string|null,          // filename title provider
 *     start?(actx): void,  stop?(): void        // optional extra listeners (SPA events…)
 *   }
 * AdapterContext: { document, window, bridge, registry, now, refresh(), log() }
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});
  const C = PyIDM.contracts;

  function isAdapter(a) {
    return Boolean(a && typeof a.id === "string" && typeof a.matches === "function" && typeof a.extract === "function");
  }

  class SiteExtractorRegistry extends C.BaseExtractor {
    constructor(adapters = []) {
      super("site-adapters");
      this._adapters = [];
      this._active = new Map(); // id -> { adapter, unregisterTitle }
      this._runSeq = new Map();
      for (const a of adapters) this.register(a);
    }

    register(adapter) {
      if (!isAdapter(adapter)) throw new TypeError("SiteExtractorRegistry.register: invalid adapter");
      if (this._adapters.some((a) => a.id === adapter.id)) return this;
      this._adapters.push(adapter);
      if (this.ctx) this._select();
      return this;
    }

    list() {
      return this._adapters.map((a) => a.id);
    }

    active() {
      return Array.from(this._active.keys());
    }

    start(ctx) {
      super.start(ctx);
      this.own(() => this._deactivateAll());
      this.own(
        ctx.on("navigate", () => {
          this._select();
          const t = setTimeout(() => this.scan("navigate"), 800);
          this.own(() => clearTimeout(t));
        })
      );
      this.own(ctx.on("player-reset", () => this.scan("player-reset")));
      this.own(ctx.on("player-added", () => this.scan("player-added")));
      this._select();
      return this.scan("start");
    }

    scan() {
      if (!this.ctx) return undefined;
      return Promise.all(Array.from(this._active.values()).map(({ adapter }) => this._run(adapter)));
    }

    _location() {
      try {
        return new URL(this.ctx.window.location.href);
      } catch (_err) {
        return null;
      }
    }

    _select() {
      const loc = this._location();
      for (const adapter of this._adapters) {
        let wanted = false;
        try {
          wanted = Boolean(loc && adapter.matches(loc));
        } catch (_err) {
          wanted = false;
        }
        if (wanted && !this._active.has(adapter.id)) this._activate(adapter);
        else if (!wanted && this._active.has(adapter.id)) this._deactivate(adapter.id);
      }
    }

    _adapterContext(adapter) {
      const ctx = this.ctx;
      return {
        document: ctx.document,
        window: ctx.window,
        bridge: ctx.services.bridge || null,
        registry: ctx.registry,
        now: ctx.now,
        refresh: () => this._run(adapter),
        log: (...args) => ctx.log("debug", `[${adapter.id}]`, ...args),
      };
    }

    _activate(adapter) {
      const entry = { adapter, unregisterTitle: null };
      if (typeof adapter.getTitle === "function" && this.ctx.titleResolver) {
        entry.unregisterTitle = this.ctx.titleResolver.addProvider((el) => adapter.getTitle(el));
      }
      this._active.set(adapter.id, entry);
      if (typeof adapter.start === "function") {
        try {
          adapter.start(this._adapterContext(adapter));
        } catch (err) {
          this.ctx.log("warn", `adapter ${adapter.id} start failed`, err);
        }
      }
    }

    _deactivate(id) {
      const entry = this._active.get(id);
      if (!entry) return;
      this._active.delete(id);
      if (entry.unregisterTitle) entry.unregisterTitle();
      if (typeof entry.adapter.stop === "function") {
        try {
          entry.adapter.stop();
        } catch (_err) {
          // adapter cleanup must not throw outward
        }
      }
      if (this.ctx) this.ctx.retract(`adapter:${id}`);
    }

    _deactivateAll() {
      for (const id of Array.from(this._active.keys())) this._deactivate(id);
    }

    /** Run one adapter with error isolation; stale async results (superseded runs) are dropped. */
    async _run(adapter) {
      if (!this.ctx || !this._active.has(adapter.id)) return;
      const seq = (this._runSeq.get(adapter.id) || 0) + 1;
      this._runSeq.set(adapter.id, seq);
      let raw;
      try {
        raw = await adapter.extract(this._adapterContext(adapter));
      } catch (err) {
        if (this.ctx) this.ctx.log("warn", `adapter ${adapter.id} extract failed`, err);
        return;
      }
      if (!this.ctx || this._runSeq.get(adapter.id) !== seq || !this._active.has(adapter.id)) return;
      const list = [].concat(raw || []).map((c) =>
        Object.assign({}, c, { source: adapter.id, discoveryMethod: "site-adapter" })
      );
      this.ctx.replace(`adapter:${adapter.id}`, list);
    }
  }

  PyIDM.SiteExtractorRegistry = SiteExtractorRegistry;
  PyIDM.siteAdapters = PyIDM.siteAdapters || [];
  if (typeof module !== "undefined" && module.exports) module.exports = { SiteExtractorRegistry };
})(typeof globalThis !== "undefined" ? globalThis : window);
