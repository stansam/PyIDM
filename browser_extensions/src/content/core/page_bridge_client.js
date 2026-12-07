/**
 * PyIDM PageBridgeClient (isolated world side of the MAIN-world bridge).
 *
 * MV3 content scripts cannot read page globals (jwplayer, videojs, hls.js, ytInitialPlayerResponse).
 * page/main_world_bridge.js runs in the MAIN world and talks to us through DOM CustomEvents whose
 * `detail` is a JSON string (strings cross the world boundary safely in Chromium and Firefox).
 *
 * Everything received here is page-controlled data: it is size-capped, JSON-parsed defensively and
 * every URL still passes createCandidate()/validate() before it can become an option.
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});
  const U = PyIDM.utils;

  const EVENT_FROM_PAGE = "pyidm:bridge";
  const EVENT_TO_PAGE = "pyidm:bridge-request";
  const MAX_DETAIL_CHARS = 4 * 1024 * 1024;

  class PageBridgeClient extends U.Emitter {
    constructor(doc) {
      super();
      this.doc = doc;
      this._pending = new Map();
      this._seq = 0;
      this._listener = (e) => this._onEvent(e);
      if (doc && typeof doc.addEventListener === "function") {
        doc.addEventListener(EVENT_FROM_PAGE, this._listener);
      }
    }

    _onEvent(e) {
      const raw = e && e.detail;
      if (typeof raw !== "string" || raw.length > MAX_DETAIL_CHARS) return;
      let msg;
      try {
        msg = JSON.parse(raw);
      } catch (_err) {
        return;
      }
      if (!msg || typeof msg !== "object" || typeof msg.kind !== "string") return;

      if (msg.kind === "probe-result" && typeof msg.id === "string") {
        const pending = this._pending.get(msg.id);
        if (pending) {
          this._pending.delete(msg.id);
          clearTimeout(pending.timer);
          pending.resolve(msg.data === undefined ? null : msg.data);
        }
        return;
      }
      this.emit(msg.kind, msg);
    }

    /** Ask the MAIN world for data (e.g. "videojs", "jwplayer", "youtube", "vimeo"). Resolves null on timeout. */
    request(probe, params = {}, timeoutMs = 1500) {
      if (!this.doc || typeof this.doc.dispatchEvent !== "function") return Promise.resolve(null);
      // S10A: Stronger request IDs to prevent page spoofing.
      const id = `q${++this._seq}_${Math.random().toString(36).slice(2, 10)}${Math.random().toString(36).slice(2, 10)}`;
      return new Promise((resolve) => {
        const timer = setTimeout(() => {
          this._pending.delete(id);
          resolve(null);
        }, timeoutMs);
        this._pending.set(id, { resolve, timer });
        try {
          const Ctor = (this.doc.defaultView && this.doc.defaultView.CustomEvent) || root.CustomEvent;
          this.doc.dispatchEvent(new Ctor(EVENT_TO_PAGE, { detail: JSON.stringify({ id, probe, params }) }));
        } catch (_err) {
          clearTimeout(timer);
          this._pending.delete(id);
          resolve(null);
        }
      });
    }

    dispose() {
      if (this.doc && typeof this.doc.removeEventListener === "function") {
        this.doc.removeEventListener(EVENT_FROM_PAGE, this._listener);
      }
      for (const p of this._pending.values()) {
        clearTimeout(p.timer);
        p.resolve(null);
      }
      this._pending.clear();
      this.clear();
    }
  }

  PageBridgeClient.EVENT_FROM_PAGE = EVENT_FROM_PAGE;
  PageBridgeClient.EVENT_TO_PAGE = EVENT_TO_PAGE;

  PyIDM.PageBridgeClient = PageBridgeClient;
  if (typeof module !== "undefined" && module.exports) module.exports = { PageBridgeClient };
})(typeof globalThis !== "undefined" ? globalThis : window);
