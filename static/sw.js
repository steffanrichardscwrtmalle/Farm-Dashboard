/* Farm Dashboard service worker — network-first / pass-through for freshness. */
const SW_VERSION = "farm-dashboard-pwa-v1";

self.addEventListener("install", (event) => {
  // Activate immediately so installability is available without a second visit.
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    (async () => {
      // Drop any caches from older experiments; this SW does not rely on offline shells.
      const keys = await caches.keys();
      await Promise.all(
        keys
          .filter((key) => key.startsWith("farm-dashboard-") && key !== SW_VERSION)
          .map((key) => caches.delete(key))
      );
      await self.clients.claim();
    })()
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") {
    return;
  }

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) {
    return;
  }

  // Network-first: always prefer live responses so dashboard data stays fresh.
  // Fall back to cache only if the network fails (best-effort; no precache).
  event.respondWith(
    (async () => {
      try {
        const fresh = await fetch(request);
        // Cache only static icons/manifest for installability resilience — never HTML/API.
        if (
          fresh.ok &&
          (url.pathname.startsWith("/static/icons/") ||
            url.pathname === "/static/manifest.webmanifest" ||
            url.pathname === "/manifest.webmanifest")
        ) {
          const cache = await caches.open(SW_VERSION);
          cache.put(request, fresh.clone());
        }
        return fresh;
      } catch (err) {
        const cached = await caches.match(request);
        if (cached) return cached;
        throw err;
      }
    })()
  );
});
