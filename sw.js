/* Vigie France — hors connexion : le réseau d'abord, la dernière copie connue si le réseau ne répond pas. */
const PREFIX = "vigie-france-", CACHE = PREFIX + "v1";
const SHELL = ["./", "manifest.webmanifest", "icons/logo.svg", "icons/icon-192.png", "data.json", "history.json", "estimation.json"];
const FONTS = ["fonts.googleapis.com", "fonts.gstatic.com"];

self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL.map(u => new Request(u, {cache: "reload"})))).then(() => self.skipWaiting()));
});
self.addEventListener("activate", e => { // ne supprime que les anciennes copies de Vigie France
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k.startsWith(PREFIX) && k !== CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim()));
});

async function networkFirst(url){
  const cache = await caches.open(CACHE), key = url.origin + url.pathname; // sans « ?t=… » : une seule copie par fichier
  const stop = new AbortController(), timer = setTimeout(() => stop.abort(), 8000);
  try {
    const r = await fetch(key, {cache: "no-cache", signal: stop.signal});
    if (r.ok) { await cache.put(key, r.clone()); return r; }
    return (await cache.match(key)) || r;
  } catch (err) {
    const copy = await cache.match(key);
    if (copy) return copy;
    throw err;
  } finally { clearTimeout(timer); }
}
async function fontFirst(req){
  const cache = await caches.open(CACHE), copy = await cache.match(req.url);
  if (copy) return copy;
  const r = await fetch(req);
  if (r.ok || r.type === "opaque") await cache.put(req.url, r.clone());
  return r;
}
self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET") return;
  if (url.origin === location.origin && url.href.startsWith(self.registration.scope)) e.respondWith(networkFirst(url));
  else if (FONTS.includes(url.hostname)) e.respondWith(fontFirst(e.request));
});
