/* Service Worker：仅缓存应用外壳，交易 API 始终走网络 */
const CACHE = "set-mobile-stability1226a";
const SHELL = [
  "./", "./index.html", "./style.css?v=4", "./app.js?v=stability1226a",
  "/static/chart-panes.js?v=panes1226a", "/static/chart-panes.css?v=panes1226a",
  "/static/comparison.js?v=stability1226a",
  "./manifest.webmanifest", "./icon-192.png", "./icon-512.png",
  "../static/vendor/lightweight-charts.js"
];
self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()).catch(() => {}));
});
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k.startsWith("set-mobile-") && k !== CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim()));
});
self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.pathname.includes("/api/")) return;
  if (url.origin !== self.location.origin) return;
  e.respondWith(
    fetch(e.request).then(res => {
      if (res && res.ok) {
        const copy = res.clone();
        caches.open(CACHE).then(c => c.put(e.request, copy)).catch(() => {});
      }
      return res;
    }).catch(() => caches.match(e.request).then(r => r || caches.match("./index.html")))
  );
});
