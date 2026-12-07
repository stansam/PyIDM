/**
 * PyIDM content ↔ background messaging.
 *  - RuntimeChannel: promise-based sendMessage with timeout + lastError / invalidated-context handling.
 *  - DesktopClient: turns a MediaOption into a START_DOWNLOAD payload and interprets the reply.
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});

  const DEFAULT_TIMEOUT_MS = 8000;

  class RuntimeChannel {
    constructor(runtime) {
      this.runtime = runtime || null;
      this._listeners = new Set();
    }

    get available() {
      return Boolean(this.runtime && typeof this.runtime.sendMessage === "function");
    }

    /** @returns {Promise<{ok:boolean, response?:any, error?:string, invalidated?:boolean}>} */
    send(message, timeoutMs = DEFAULT_TIMEOUT_MS) {
      if (!this.available) {
        return Promise.resolve({ ok: false, error: "Extension messaging runtime unavailable.", invalidated: true });
      }
      return new Promise((resolve) => {
        let settled = false;
        const finish = (value) => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          resolve(value);
        };
        const timer = setTimeout(() => finish({ ok: false, error: "timeout" }), timeoutMs);
        try {
          this.runtime.sendMessage(message, (response) => {
            const lastErr = this.runtime && this.runtime.lastError;
            if (lastErr) {
              finish({ ok: false, error: lastErr.message || "Extension background worker unavailable." });
              return;
            }
            finish({ ok: true, response });
          });
        } catch (err) {
          finish({
            ok: false,
            error: (err && err.message) || "Extension context invalidated. Reload the page.",
            invalidated: true,
          });
        }
      });
    }

    /** Subscribe to background → content pushes. Returns an unsubscribe function. */
    onMessage(handler) {
      if (!this.runtime || !this.runtime.onMessage || typeof this.runtime.onMessage.addListener !== "function") {
        return () => {};
      }
      const wrapped = (message, sender) => {
        if (!message || typeof message !== "object") return undefined;
        // Only accept messages from our own extension (background), never from other extensions.
        if (sender && sender.id && this.runtime.id && sender.id !== this.runtime.id) return undefined;
        try {
          handler(message, sender);
        } catch (_err) {
          // handler errors must not break other listeners
        }
        return undefined;
      };
      this.runtime.onMessage.addListener(wrapped);
      this._listeners.add(wrapped);
      return () => {
        this._listeners.delete(wrapped);
        try {
          this.runtime.onMessage.removeListener(wrapped);
        } catch (_err) {
          // context may already be gone
        }
      };
    }

    dispose() {
      for (const l of Array.from(this._listeners)) {
        try {
          this.runtime.onMessage.removeListener(l);
        } catch (_err) {
          // ignore
        }
      }
      this._listeners.clear();
    }
  }

  const OFFLINE_RE = /not running|disconnected|offline|unavailable|timed out|context invalidated/i;

  class DesktopClient {
    constructor(channel, { timeoutMs = DEFAULT_TIMEOUT_MS } = {}) {
      this.channel = channel;
      this.timeoutMs = timeoutMs;
    }

    static buildPayload(option, pageUrl) {
      // Legacy media_type kept for the existing desktop API (AUDIO_ONLY for progressive audio files).
      const legacyType =
        option.mediaType === "PROGRESSIVE" && option.resourceType === "audio" ? "AUDIO_ONLY" : option.mediaType;
      
      // S15: Capture cookies and referrer
      // Note: document.cookie only returns non-HttpOnly cookies
      const cookies = typeof document !== "undefined" ? document.cookie : "";
      const referrer = typeof document !== "undefined" ? document.referrer : "";
      
      return {
        url: option.url,
        title: option.title,
        filename: option.filename,
        container: option.container,
        quality: option.quality,
        size_str: option.sizeStr || "",
        size_bytes: option.sizeBytes || null,
        media_type: legacyType,
        resource_type: option.resourceType,
        width: option.width || null,
        height: option.height || null,
        bitrate: option.bitrate || null,
        codecs: option.codecs || null,
        is_live: Boolean(option.isLive),
        companion_audio_url: option.companionAudioUrl || null,
        variant: option.variant || null,
        page_url: pageUrl || "",
        cookies: cookies,
        referrer: referrer,
      };
    }

    /** @returns {Promise<{ok:boolean, offline?:boolean, reason?:string}>} */
    async sendDownload(option, pageUrl) {
      const result = await this.channel.send(
        { action: "START_DOWNLOAD", payload: DesktopClient.buildPayload(option, pageUrl) },
        this.timeoutMs
      );
      if (!result.ok) {
        const reason =
          result.error === "timeout" ? "Request timed out — PyIDM desktop app did not respond." : result.error;
        return { ok: false, offline: true, reason };
      }
      const response = result.response;
      if (!response || typeof response !== "object") {
        return { ok: false, offline: true, reason: "Empty response from PyIDM background worker." };
      }
      if (response.type === "DOWNLOAD_ACCEPTED" || response.status === "prompted" || response.status === "enqueued") {
        return { ok: true };
      }
      const reason = typeof response.reason === "string" ? response.reason : "Download rejected by PyIDM.";
      return { ok: false, offline: OFFLINE_RE.test(reason), reason };
    }
  }

  PyIDM.RuntimeChannel = RuntimeChannel;
  PyIDM.DesktopClient = DesktopClient;
  if (typeof module !== "undefined" && module.exports) module.exports = { RuntimeChannel, DesktopClient };
})(typeof globalThis !== "undefined" ? globalThis : window);
