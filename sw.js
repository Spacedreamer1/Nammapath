const SHELL_CACHE = "isri-shell-v1";
const ASSET_CACHE = "isri-assets-v1";

const SHELL_FILES = [
  "/",
  "/dashboard.html",
  "/manifest.json",
  "/icon.svg",
  "/pwa-192x192.png",
  "/pwa-512x512.png",
  "/apple-touch-icon.png"
];

const EXTERNAL_APP_ASSETS = [
  "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css",
  "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
];

const LIVE_API_PREFIXES = [
  "/crossings",
  "/stations",
  "/trains",
  "/feed",
  "/hazards",
  "/pothole",
  "/uturn",
  "/flood",
  "/emergency",
  "/peak-windows",
  "/parking",
  "/narrow-lanes",
  "/route",
  "/traffic",
  "/geocode",
  "/maps",
  "/health",
  "/state",
  "/goods-train",
  "/avoid-polygons"
];

const TILE_HOST_SUBSTRINGS = [
  "tile.openstreetmap.org",
  "basemaps.cartocdn.com",
  "server.arcgisonline.com",
  "api.tomtom.com"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    (async () => {
      const shell = await caches.open(SHELL_CACHE);
      await shell.addAll(SHELL_FILES);
      try {
        const assets = await caches.open(ASSET_CACHE);
        await Promise.allSettled(
          EXTERNAL_APP_ASSETS.map(async (url) => {
            const resp = await fetch(url, { mode: "cors" });
            if (resp && resp.ok) await assets.put(url, resp);
          })
        );
      } catch {
        // External CDN caching is best-effort
      }
      await self.skipWaiting();
    })()
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    (async () => {
      const keys = await caches.keys();
      await Promise.all(
        keys
          .filter((k) => k !== SHELL_CACHE && k !== ASSET_CACHE)
          .map((k) => caches.delete(k))
      );
      await self.clients.claim();
    })()
  );
});

self.addEventListener("message", (event) => {
  if (event.data && event.data.type === "SKIP_WAITING") {
    self.skipWaiting();
  }
});

self.addEventListener("sync", (event) => {
  if (event.tag === "isri-sync-jolts") {
    event.waitUntil(
      self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clients) => {
        clients.forEach((client) => client.postMessage({ type: "ISRI_FLUSH_JOLTS" }));
      })
    );
  }
});

function isLiveApiPath(pathname) {
  return LIVE_API_PREFIXES.some((prefix) => pathname === prefix || pathname.startsWith(prefix + "/"));
}

function isTileHost(hostname) {
  return TILE_HOST_SUBSTRINGS.some((host) => hostname.includes(host));
}

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;

  const url = new URL(req.url);
  if (isTileHost(url.hostname)) return;

  const isSameOrigin = url.origin === self.location.origin;
  if (isSameOrigin && isLiveApiPath(url.pathname)) return;

  // Network-first with cached shell fallback for navigation & dashboard.html
  if (
    req.mode === "navigate" ||
    (isSameOrigin && (url.pathname === "/" || url.pathname === "/dashboard.html"))
  ) {
    event.respondWith(
      (async () => {
        try {
          const fresh = await fetch(req);
          if (fresh && fresh.ok) {
            const cache = await caches.open(SHELL_CACHE);
            cache.put(url.pathname === "/dashboard.html" ? "/dashboard.html" : "/", fresh.clone());
          }
          return fresh;
        } catch {
          const cache = await caches.open(SHELL_CACHE);
          return (
            (await cache.match("/")) ||
            (await cache.match("/dashboard.html")) ||
            Response.error()
          );
        }
      })()
    );
    return;
  }

  // Cache-first for app icons, manifest, and cached Leaflet assets
  const isShellAsset =
    isSameOrigin &&
    (url.pathname === "/manifest.json" ||
      url.pathname === "/icon.svg" ||
      url.pathname.endsWith(".png"));
  const isLeafletAsset = EXTERNAL_APP_ASSETS.includes(req.url);

  if (isShellAsset || isLeafletAsset) {
    event.respondWith(
      (async () => {
        const cached = await caches.match(req);
        if (cached) return cached;
        try {
          const resp = await fetch(req);
          if (resp && resp.ok) {
            const targetCache = await caches.open(isShellAsset ? SHELL_CACHE : ASSET_CACHE);
            targetCache.put(req, resp.clone());
          }
          return resp;
        } catch {
          return Response.error();
        }
      })()
    );
  }
});
