/**
 * PyIDM content <-> background messaging.
 *  - RuntimeChannel: promise-based sendMessage with timeout + lastError / invalidated-context handling.
 *  - DesktopClient: turns a MediaOption into a START_DOWNLOAD payload and interprets the reply.
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});

  const DEFAULT_TIMEOUT_MS = 68000;

  const ERROR_CODES = Object.freeze({
    HOST_NOT_REGISTERED: "HOST_NOT_REGISTERED",
    HOST_FORBIDDEN: "HOST_FORBIDDEN",
    HOST_LAUNCH_FAILED: "HOST_LAUNCH_FAILED",
    CONNECTION_LOST: "CONNECTION_LOST",
    INVALID_RESPONSE: "INVALID_RESPONSE",
    PYIDM_UNAVAILABLE: "PYIDM_UNAVAILABLE",
    REQUEST_REJECTED: "REQUEST_REJECTED",
    REQUEST_CANCELLED: "REQUEST_CANCELLED",
  });

  const UNAVAILABLE_CODES = new Set([ERROR_CODES.PYIDM_UNAVAILABLE]);

  function classifyErrorCode(explicitCode, reason = "") {
    if (typeof explicitCode === "string" && Object.values(ERROR_CODES).includes(explicitCode)) {
      return explicitCode;
    }
    const text = String(reason || "");
    if (/not found|not registered|host is not registered/i.test(text)) return ERROR_CODES.HOST_NOT_REGISTERED;
    if (/forbidden|not authorized|access.*denied/i.test(text)) return ERROR_CODES.HOST_FORBIDDEN;
    if (/launcher|failed to start|exited/i.test(text)) return ERROR_CODES.HOST_LAUNCH_FAILED;
    if (/connection.*lost|disconnected/i.test(text)) return ERROR_CODES.CONNECTION_LOST;
    if (/invalid response|malformed|unexpected response/i.test(text)) return ERROR_CODES.INVALID_RESPONSE;
    if (/cancelled|rejected|invalid url/i.test(text)) return ERROR_CODES.REQUEST_REJECTED;
    if (/not running|offline|unavailable|timed out|context invalidated/i.test(text)) {
      return ERROR_CODES.PYIDM_UNAVAILABLE;
    }
    return ERROR_CODES.REQUEST_REJECTED;
  }

  class RuntimeChannel {
    constructor(runtime) {
      this.runtime = runtime || null;
      this._listeners = new Set();
    }

    get available() {
      return Boolean(this.runtime && typeof this.runtime.sendMessage === "function");
    }

    get supportsPort() {
      return Boolean(this.runtime && typeof this.runtime.connect === "function");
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

    /**
     * Send a download request over a persistent extension port so the background can stream
     * stage updates ("sending") before the final desktop response arrives.
     */
    sendWithStages(portName, message, { timeoutMs = DEFAULT_TIMEOUT_MS, onStage } = {}) {
      if (!this.supportsPort) {
        return this.send(message, timeoutMs);
      }
      return new Promise((resolve) => {
        let settled = false;
        let port = null;
        const finish = (value) => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          if (port && typeof port.disconnect === "function") {
            try {
              port.disconnect();
            } catch (_err) {
              // ignore
            }
          }
          resolve(value);
        };
        const timer = setTimeout(() => finish({ ok: false, error: "timeout" }), timeoutMs);
        try {
          port = this.runtime.connect({ name: portName });
          port.onMessage.addListener((msg) => {
            if (!msg || typeof msg !== "object") return;
            if (msg.type === "STAGE" && typeof onStage === "function") {
              onStage(msg.stage);
              return;
            }
            if (msg.type === "RESULT") {
              finish({ ok: true, response: msg.response });
            }
          });
          port.onDisconnect.addListener(() => {
            const lastErr = this.runtime && this.runtime.lastError;
            finish({
              ok: false,
              error: (lastErr && lastErr.message) || "Extension background worker disconnected.",
            });
          });
          port.postMessage(message);
        } catch (err) {
          finish({
            ok: false,
            error: (err && err.message) || "Extension context invalidated. Reload the page.",
            invalidated: true,
          });
        }
      });
    }

    /** Subscribe to background -> content pushes. Returns an unsubscribe function. */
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

  class DesktopClient {
    constructor(channel, { timeoutMs = DEFAULT_TIMEOUT_MS } = {}) {
      this.channel = channel;
      this.timeoutMs = timeoutMs;
    }

    static buildPayload(option, pageUrl) {
      // Legacy media_type kept for the existing desktop API (AUDIO_ONLY for progressive audio files).
      const legacyType =
        option.mediaType === "PROGRESSIVE" && option.resourceType === "audio" ? "AUDIO_ONLY" : option.mediaType;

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
        cookies,
        referrer,
      };
    }

    /** @returns {Promise<{ok:boolean, status?:string, errorCode?:string, offline?:boolean, reason?:string}>} */
    async sendDownload(option, pageUrl, onStage) {
      const message = { action: "START_DOWNLOAD", payload: DesktopClient.buildPayload(option, pageUrl) };
      const result = this.channel.supportsPort
        ? await this.channel.sendWithStages("pyidm-download", message, { timeoutMs: this.timeoutMs, onStage })
        : await (() => {
            if (typeof onStage === "function") onStage("sending");
            return this.channel.send(message, this.timeoutMs);
          })();

      if (!result.ok) {
        const reason =
          result.error === "timeout" ? "Request timed out — PyIDM desktop app did not respond." : result.error;
        return {
          ok: false,
          errorCode: ERROR_CODES.PYIDM_UNAVAILABLE,
          offline: true,
          reason,
        };
      }

      const response = result.response;
      if (!response || typeof response !== "object") {
        return {
          ok: false,
          errorCode: ERROR_CODES.INVALID_RESPONSE,
          offline: false,
          reason: "Empty or invalid response from PyIDM background worker.",
        };
      }

      if (response.type === "DOWNLOAD_ACCEPTED") {
        const status = typeof response.status === "string" ? response.status.toLowerCase() : "enqueued";
        return {
          ok: true,
          status,
          downloadId: response.download_id || "",
          filename: response.filename || "",
        };
      }

      if (response.type === "DOWNLOAD_REJECTED") {
        const reason =
          typeof response.reason === "string" && response.reason
            ? response.reason
            : "Download rejected by PyIDM.";
        const errorCode = classifyErrorCode(response.error_code, reason);
        return {
          ok: false,
          errorCode,
          offline: UNAVAILABLE_CODES.has(errorCode),
          reason,
        };
      }

      const errReason =
        (typeof response.error === "string" && response.error) ||
        (typeof response.reason === "string" && response.reason) ||
        "Received an invalid response from PyIDM.";
      return {
        ok: false,
        errorCode: ERROR_CODES.INVALID_RESPONSE,
        offline: false,
        reason: errReason,
      };
    }
  }

  PyIDM.ERROR_CODES = ERROR_CODES;
  PyIDM.RuntimeChannel = RuntimeChannel;
  PyIDM.DesktopClient = DesktopClient;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = { ERROR_CODES, RuntimeChannel, DesktopClient, classifyErrorCode };
  }
})(typeof globalThis !== "undefined" ? globalThis : window);
