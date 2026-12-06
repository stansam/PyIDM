/**
 * PyIDM content-script bootstrap (last file of the content bundle).
 *
 * Wiring only:  services → DiscoveryCoordinator + extractors → OverlayManager → DesktopClient.
 * The coordinator receives extractors through register(); it knows nothing about their internals.
 */
(function (root) {
  "use strict";

  const PyIDM = root.PyIDM || (root.PyIDM = {});

  function createPyIDM({ document: doc, window: win, runtime, adapters, config, log } = {}) {
    const channel = new PyIDM.RuntimeChannel(runtime);
    const bridge = new PyIDM.PageBridgeClient(doc);
    const registry = new PyIDM.PlayerRegistry({ window: win });
    const titleResolver = new PyIDM.TitleResolver({ document: doc, window: win });

    const coordinator = new PyIDM.DiscoveryCoordinator({
      document: doc,
      window: win,
      registry,
      titleResolver,
      services: { channel, bridge },
      config,
      log,
    });

    // Implementation order from the plan: DOM + network → manifest → frames → player config → sites.
    coordinator
      .register(new PyIDM.DOMExtractor())
      .register(new PyIDM.NetworkExtractor())
      .register(new PyIDM.ManifestExtractor())
      .register(new PyIDM.FrameExtractor())
      .register(new PyIDM.PlayerConfigExtractor())
      .register(new PyIDM.SiteExtractorRegistry(adapters || PyIDM.siteAdapters || []));

    const overlayManager = new PyIDM.OverlayManager({
      coordinator,
      desktopClient: new PyIDM.DesktopClient(channel),
      document: doc,
      window: win,
    });

    return {
      coordinator,
      overlayManager,
      registry,
      channel,
      bridge,
      start() {
        overlayManager.start();
        coordinator.start();
      },
      stop() {
        coordinator.stop();
        overlayManager.stop();
        bridge.dispose();
        channel.dispose();
      },
    };
  }

  PyIDM.createPyIDM = createPyIDM;

  const inExtension =
    typeof window !== "undefined" &&
    typeof document !== "undefined" &&
    typeof chrome !== "undefined" &&
    chrome.runtime &&
    chrome.runtime.id;

  if (inExtension && !root.__pyidmInstance) {
    const debug = (() => {
      try {
        return window.localStorage && window.localStorage.getItem("pyidm:debug") === "1";
      } catch (_err) {
        return false;
      }
    })();
    const instance = createPyIDM({
      document,
      window,
      runtime: chrome.runtime,
      log: debug ? (level, ...args) => console[level === "warn" ? "warn" : "debug"]("[PyIDM]", ...args) : undefined,
    });
    root.__pyidmInstance = instance;
    instance.start();
  }

  if (typeof module !== "undefined" && module.exports) module.exports = { createPyIDM };
})(typeof globalThis !== "undefined" ? globalThis : window);
