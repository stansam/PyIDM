/**
 * PyIDM Extension Background Service Worker
 * Bridges Content Scripts to Desktop App via Native Messaging (or local loopback fallback).
 */

const NATIVE_HOST_NAME = "com.pyidm.native.host";
const FALLBACK_API_URL = "http://127.0.0.1:8743/api/v1/downloads";
const FALLBACK_API_KEY = "pyidm-local-dev-secret-key-256";

let nativePort = null;
const pendingRequests = new Map();
let requestCounter = 0;

// Tab ID -> Array<MediaVariant>
const tabVariantsMap = new Map();

function connectNativePort() {
  if (nativePort) return nativePort;

  try {
    nativePort = chrome.runtime.connectNative(NATIVE_HOST_NAME);
    nativePort.onMessage.addListener(handleNativeMessage);
    nativePort.onDisconnect.addListener(() => {
      nativePort = null;
    });
  } catch (err) {
    nativePort = null;
  }
  return nativePort;
}

function handleNativeMessage(response) {
  const reqId = response.request_id;
  if (reqId && pendingRequests.has(reqId)) {
    const callback = pendingRequests.get(reqId);
    pendingRequests.delete(reqId);
    callback(response);
  }
}

function sendNativeOrFallback(message, callback) {
  const reqId = `req_${++requestCounter}`;
  message.request_id = reqId;

  // 1. Try local HTTP loopback API first (communicates directly with running GUI)
  if (message.type === "ENQUEUE_MEDIA_DOWNLOAD" || message.type === "ENQUEUE_DOWNLOAD") {
    fetch(FALLBACK_API_URL, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-PyIDM-Key": FALLBACK_API_KEY,
      },
      body: JSON.stringify({
        url: message.url,
        filename: message.title ? `${message.title}.${message.container || "mp4"}` : null,
        headers: message.headers || {},
        page_url: message.page_url || "",
        size_str: message.size_str || message.quality || "",
      }),
    })
      .then((res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.json();
      })
      .then((data) => {
        if (callback) callback({ type: "DOWNLOAD_ACCEPTED", ...data });
      })
      .catch(() => {
        // 2. If GUI loopback API is offline, fall back to Native Messaging host
        const port = connectNativePort();
        if (port) {
          if (callback) pendingRequests.set(reqId, callback);
          try {
            port.postMessage(message);
          } catch (err) {
            nativePort = null;
            if (callback) callback({ type: "DOWNLOAD_REJECTED", reason: "Native host disconnected" });
          }
        } else if (callback) {
          callback({ type: "DOWNLOAD_REJECTED", reason: "PyIDM desktop app is not running" });
        }
      });
    return;
  }

  // For non-download messages (e.g. PARSE_MANIFEST), route via native host
  const port = connectNativePort();
  if (port) {
    if (callback) pendingRequests.set(reqId, callback);
    try {
      port.postMessage(message);
    } catch (err) {
      nativePort = null;
    }
  }
}

function parseHlsMasterInWorker(manifestText, masterUrl) {
  const variants = [];
  const lines = manifestText.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (line.startsWith("#EXT-X-STREAM-INF:")) {
      const attrStr = line.substring("#EXT-X-STREAM-INF:".length);
      const attrs = {};
      const re = /([A-Z0-9-]+)=(?:"([^"]*)"|([^,]*))/g;
      let m;
      while ((m = re.exec(attrStr)) !== null) {
        attrs[m[1]] = m[2] !== undefined ? m[2] : m[3];
      }

      if (i + 1 < lines.length) {
        const nextLine = lines[i + 1];
        if (!nextLine.startsWith("#")) {
          const variantUrl = new URL(nextLine, masterUrl).href;
          const res = attrs["RESOLUTION"] || "";
          let quality = "Auto";
          let height = 0;
          let width = 0;

          if (res && res.includes("x")) {
            const parts = res.split("x");
            width = parseInt(parts[0], 10) || 0;
            height = parseInt(parts[1], 10) || 0;
            if (height >= 1080) quality = "1080p Full HD";
            else if (height >= 720) quality = "720p HD";
            else if (height >= 480) quality = "480p SD";
            else if (height >= 360) quality = "360p SD";
            else if (height > 0) quality = `${height}p`;
          }

          const bandwidth = parseInt(attrs["BANDWIDTH"] || "0", 10) || 0;
          let meta = res;
          if (bandwidth > 0) {
            const mbps = (bandwidth / 1000000).toFixed(1);
            meta = `${res} (${mbps} Mbps)`;
          }

          variants.push({
            id: `hls_${variants.length}_${height}`,
            url: variantUrl,
            quality_label: quality,
            resolution: res,
            width: width,
            height: height,
            bitrate_bps: bandwidth,
            container: "mp4",
            meta: meta,
          });
          i++;
        }
      }
    }
  }

  // Sort descending by resolution height then bitrate
  variants.sort((a, b) => (b.height || 0) - (a.height || 0) || (b.bitrate_bps || 0) - (a.bitrate_bps || 0));
  return variants;
}

function deduplicateVariants(variants) {
  const seen = new Set();
  const deduped = [];
  for (const v of variants) {
    const key = `${v.quality_label}_${v.resolution}`;
    if (!seen.has(key)) {
      seen.add(key);
      deduped.push(v);
    }
  }
  return deduped;
}

// Initialize stream sniffer
initStreamSniffer((tabId, url, mediaType, mediaItem) => {
  if (mediaType === "HLS" || mediaType === "DASH") {
    // Attempt fetching manifest content directly in extension context with cookies
    fetch(url)
      .then((res) => (res.ok ? res.text() : ""))
      .catch(() => "")
      .then((manifestText) => {
        if (!manifestText) return;

        // 1. Direct parsing in worker
        let parsedVariants = [];
        if (mediaType === "HLS") {
          parsedVariants = parseHlsMasterInWorker(manifestText, url);
        }

        if (parsedVariants.length > 0) {
          const current = tabVariantsMap.get(tabId) || [];
          const combined = deduplicateVariants(parsedVariants.concat(current));
          tabVariantsMap.set(tabId, combined);

          chrome.tabs
            .sendMessage(tabId, {
              action: "STREAM_VARIANTS_UPDATED",
              variants: combined,
            })
            .catch(() => {});
        } else {
          // If this is a standalone media playlist with #EXTINF segments
          if (manifestText.includes("#EXTINF")) {
            const existing = tabVariantsMap.get(tabId) || [];
            if (existing.length === 0) {
              // Extract resolution hint from URL if present (e.g. 850x480)
              let height = 720;
              let quality = "HD Video";
              const resMatch = url.match(/(\d{3,4})x(\d{3,4})/);
              if (resMatch) {
                height = parseInt(resMatch[2], 10);
                if (height >= 1080) quality = "1080p Full HD";
                else if (height >= 720) quality = "720p HD";
                else if (height >= 480) quality = "480p SD";
                else if (height >= 360) quality = "360p SD";
                else quality = `${height}p`;
              }

              const single = [{
                id: `hls_stream_${Date.now()}`,
                url: url,
                quality_label: quality,
                resolution: resMatch ? `${resMatch[1]}x${resMatch[2]}` : "HD",
                height: height,
                container: "mp4",
                meta: "HLS Stream",
                bitrate_bps: 2500000,
              }];
              tabVariantsMap.set(tabId, single);
              chrome.tabs
                .sendMessage(tabId, {
                  action: "STREAM_VARIANTS_UPDATED",
                  variants: single,
                })
                .catch(() => {});
            }
          }
        }

        // Also pass to native host parser if available
        sendNativeOrFallback(
          {
            type: "PARSE_MANIFEST",
            url: url,
            content: manifestText || "",
          },
          (resp) => {
            if (resp && resp.variants && resp.variants.length > 0) {
              const current = tabVariantsMap.get(tabId) || [];
              const combined = deduplicateVariants(resp.variants.concat(current));
              tabVariantsMap.set(tabId, combined);

              chrome.tabs
                .sendMessage(tabId, {
                  action: "STREAM_VARIANTS_UPDATED",
                  variants: combined,
                })
                .catch(() => {});
            }
          }
        );
      });
  } else if (mediaItem) {
    // Progressive media file captured
    chrome.tabs
      .sendMessage(tabId, {
        action: "MEDIA_SNIFFED",
        mediaItem: mediaItem,
      })
      .catch(() => {});
  }
});

// Clean up tabs
chrome.tabs.onRemoved.addListener((tabId) => {
  tabVariantsMap.delete(tabId);
});

// Context Menu Setup
chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({
    id: "pyidm_download_link",
    title: "Download with PyIDM",
    contexts: ["link", "video", "audio"],
  });
});

chrome.contextMenus.onClicked.addListener((info, tab) => {
  const targetUrl = info.linkUrl || info.srcUrl;
  if (info.menuItemId === "pyidm_download_link" && targetUrl) {
    sendNativeOrFallback({
      type: "ENQUEUE_DOWNLOAD",
      url: targetUrl,
      page_url: tab ? tab.url : "",
    });
  }
});

// Content Script Message Handling
chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message.action === "START_DOWNLOAD") {
    sendNativeOrFallback(
      {
        type: "ENQUEUE_MEDIA_DOWNLOAD",
        ...message.payload,
      },
      (res) => sendResponse(res)
    );
    return true; // Keep message channel open for async response
  } else if (message.action === "QUERY_TAB_STREAMS") {
    const tabId = sender.tab ? sender.tab.id : -1;
    const variants = tabVariantsMap.get(tabId) || [];
    const media = getTabMedia(tabId) || [];
    const tabTitle = sender.tab && typeof sender.tab.title === "string" ? sender.tab.title : "";
    const tabUrl = sender.tab && typeof sender.tab.url === "string" ? sender.tab.url : "";
    sendResponse({ variants, media, tabTitle, tabUrl });
  }
});
