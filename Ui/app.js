"use strict";
const TOKEN = document.querySelector('meta[name="token"]').content;
const $ = (id) => document.getElementById(id);
const REDUCED = matchMedia("(prefers-reduced-motion: reduce)").matches;
const IDLE_MS = 2 * 60 * 1000;
let all = [], activeTag = null, canWrite = false;

const safeUrl = (u) => /^https?:\/\//i.test(u);
const hostOf = (u) => { try { return new URL(u).hostname.replace(/^www\./, ""); } catch { return u; } };
const hash = (s) => { let h = 2166136261; for (const c of s) { h ^= c.charCodeAt(0); h = Math.imul(h, 16777619); } return h >>> 0; };

async function api(path, body) {
  const r = await fetch(path, { method: "POST", body: JSON.stringify(body),
    headers: { "Content-Type": "application/json", "X-Token": TOKEN } });
  return r.json();
}
async function load() {
  try {
    const d = await (await fetch("/api/bookmarks")).json();
    if (!d.bookmarks) throw new Error(d.message || "unreadable");
    all = d.bookmarks; canWrite = d.can_write;
  } catch (e) { $("count").textContent = "Could not read your links: " + e.message; return; }
  $("readonly").hidden = canWrite; $("addBtn").hidden = !canWrite;
  render();
}

function render() {
  const term = $("q").value.trim().toLowerCase(), sort = $("sort").value;
  const counts = {};
  for (const b of all) for (const t of b.tags || []) counts[t] = (counts[t] || 0) + 1;
  $("tags").replaceChildren(...Object.keys(counts).sort().map((t) => {
    const c = document.createElement("button");
    c.className = "chip" + (t === activeTag ? " on" : "");
    c.textContent = `${t} (${counts[t]})`;
    c.onclick = () => { activeTag = activeTag === t ? null : t; render(); };
    return c;
  }));

  const rows = all.filter((b) => (!activeTag || (b.tags || []).includes(activeTag)) &&
    (!term || [b.title, b.url, b.description || "", ...(b.tags || [])].join(" ").toLowerCase().includes(term)));
  rows.sort(sort === "az" ? (a, b) => a.title.localeCompare(b.title)
    : sort === "old" ? (a, b) => (a.added_at - b.added_at) || (a.number - b.number)
    : (a, b) => (b.added_at - a.added_at) || (b.number - a.number));
  $("count").textContent = rows.length === all.length ? `${all.length} links` : `${rows.length} of ${all.length} links`;

  $("list").replaceChildren(...(rows.length ? rows.map(row) : [emptyState()]));
}

function emptyState() {
  const li = document.createElement("li"); li.className = "empty"; li.style.display = "block";
  li.textContent = all.length ? "No links match. Clear the search or pick another tag."
                              : "Nothing saved yet. Press n, or paste a link, to add your first one.";
  return li;
}

function row(b) {
  const li = document.createElement("li"), body = document.createElement("div");
  const disc = document.createElement("span");
  disc.className = "disc"; disc.setAttribute("aria-hidden", "true");
  disc.style.background = `hsl(${hash(hostOf(b.url)) % 360} 38% 38%)`;
  disc.textContent = (hostOf(b.url)[0] || "?").toUpperCase();
  body.className = "body";

  const a = document.createElement("a"); a.className = "t"; a.textContent = b.title;
  if (safeUrl(b.url)) { a.href = b.url; a.target = "_blank"; a.rel = "noopener noreferrer"; }
  const host = document.createElement("span"); host.className = "host"; host.textContent = hostOf(b.url); host.title = b.url;
  body.append(a, host);
  if (b.description) { const p = document.createElement("p"); p.className = "desc"; p.textContent = b.description; body.append(p); }
  for (const t of b.tags || []) {
    const g = document.createElement("button"); g.className = "tg"; g.textContent = t;
    g.onclick = () => { activeTag = t; render(); }; body.append(g);
  }
  li.append(disc, body);
  if (canWrite) {
    const del = document.createElement("button"); del.className = "del quiet"; del.textContent = "Delete";
    del.setAttribute("aria-label", "Delete " + b.title);
    del.onclick = async () => {
      if (!confirm(`Delete "${b.title}"?`)) return;
      const r = await api("/api/remove", { number: b.number, url: b.url });
      if (!r.ok) alert(r.message);
      load();
    };
    li.append(del);
  }
  return li;
}

/* ---------- adding ---------- */
const dlg = $("dlg");
function say(msg, bad) { $("status").textContent = msg; $("status").className = bad ? "err" : ""; }
function openAdd(url = "", title = "") {
  if (!canWrite || dlg.open) return;
  $("u").value = url; $("t").value = title; $("g").value = ""; say("");
  dlg.showModal(); (url ? $("t") : $("u")).focus();
}
$("addBtn").onclick = () => openAdd();
$("cancel").onclick = () => dlg.close();
$("form").onsubmit = async (e) => {
  e.preventDefault();
  $("save").disabled = true; say("Saving. Fetching the page title can take a few seconds.");
  try {
    const r = await api("/api/add", { url: $("u").value, title: $("t").value, tags: $("g").value.split(",") });
    if (r.ok) { dlg.close(); await load(); }
    else say(r.duplicate ? "You already saved that link." : r.message, true);
  } catch { say("Could not reach the local server. Is vaultkit still running?", true); }
  $("save").disabled = false;
};
$("bm").setAttribute("href", `javascript:(()=>{window.open('${location.origin}/?add='+encodeURIComponent(location.href)+'&title='+encodeURIComponent(document.title),'_blank')})()`);

document.addEventListener("paste", (e) => {
  if (/INPUT|TEXTAREA/.test(document.activeElement.tagName)) return;
  const text = (e.clipboardData.getData("text") || "").trim();
  if (/^https?:\/\/\S+$/i.test(text)) { e.preventDefault(); openAdd(text); }
});
const params = new URLSearchParams(location.search);
const incoming = params.get("add");
history.replaceState(null, "", location.pathname);  // never save from a link without a click

/* ---------- export ---------- */
$("exportBtn").onclick = () => {
  const data = all.map(({ number, ...rest }) => rest);
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
  a.download = `linkvault-${new Date().toISOString().slice(0, 10)}.json`; a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
};

/* ---------- night sky: every link is a star, shared tags join them into constellations ---------- */
const night = $("night"), canvas = $("sky"), ctx = canvas.getContext("2d");
let stars = [], dust = [], lines = [], raf = 0, nightStart = 0, pickTimer = 0;
const rng = (seed) => () => { seed |= 0; seed = (seed + 0x6d2b79f5) | 0; let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
  t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };

function buildSky() {
  stars = all.map((b) => { const r = rng(hash(b.url));
    return { b, x: r(), y: r(), ph: r() * 6.28, size: 1.5 + Math.min(2, (b.tags || []).length * .5) + r() }; });
  dust = Array.from({ length: 160 }, (_, i) => { const r = rng(i + 7);
    return { x: r(), y: r(), size: r() + .3, ph: r() * 6.28 }; });
  const byTag = {};
  stars.forEach((s, i) => (s.b.tags || []).forEach((t) => (byTag[t] ||= []).push(i)));
  lines = Object.values(byTag).flatMap((a) => a.slice(1).map((v, k) => [a[k], v]));
}
const pos = (s, t, w, h) => REDUCED ? [s.x * w, s.y * h]
  : [s.x * w + Math.sin(t / 9000 + s.ph) * 12, s.y * h + Math.cos(t / 11000 + s.ph) * 12];

let current = null, ringAt = 0;
function frame(t) {
  const dpr = devicePixelRatio || 1, w = innerWidth, h = innerHeight;
  if (canvas.width !== w * dpr || canvas.height !== h * dpr) { canvas.width = w * dpr; canvas.height = h * dpr; }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.clearRect(0, 0, w, h);
  for (const d of dust) {
    ctx.fillStyle = `rgba(190,200,240,${(.25 + .2 * Math.sin(t / 2300 + d.ph)) * (REDUCED ? 1 : 1)})`;
    ctx.fillRect(d.x * w, d.y * h, d.size, d.size);
  }
  ctx.strokeStyle = "rgba(242,230,194,.17)"; ctx.lineWidth = 1; ctx.beginPath();
  for (const [a, b] of lines) { const p = pos(stars[a], t, w, h), q = pos(stars[b], t, w, h); ctx.moveTo(...p); ctx.lineTo(...q); }
  ctx.stroke();
  for (const s of stars) {
    const [x, y] = pos(s, t, w, h), a = REDUCED ? .85 : .6 + .4 * Math.sin(t / 1300 + s.ph);
    ctx.fillStyle = `rgba(242,230,194,${a})`; ctx.beginPath(); ctx.arc(x, y, s.size, 0, 6.283); ctx.fill();
  }
  if (current) {
    const [x, y] = pos(current, t, w, h), k = Math.min(1, (t - ringAt) / 2500);
    ctx.strokeStyle = `rgba(242,230,194,${.8 * (1 - k)})`; ctx.lineWidth = 1.5;
    ctx.beginPath(); ctx.arc(x, y, 6 + k * 34, 0, 6.283); ctx.stroke();
    ctx.fillStyle = "#fff"; ctx.beginPath(); ctx.arc(x, y, current.size + 1.5, 0, 6.283); ctx.fill();
  }
  raf = requestAnimationFrame(frame);
}

function showPick() {
  const el = $("pick"); el.classList.remove("show");
  setTimeout(() => {
    if (!stars.length) { el.removeAttribute("href"); el.replaceChildren(Object.assign(document.createElement("b"),
      { textContent: "Your sky is empty. Every link you save becomes a star." })); el.classList.add("show"); return; }
    current = stars[Math.floor(Math.random() * stars.length)]; ringAt = performance.now();
    const b = document.createElement("b"), s = document.createElement("span");
    b.textContent = current.b.title; s.textContent = hostOf(current.b.url);
    el.replaceChildren(b, s);
    if (safeUrl(current.b.url)) el.href = current.b.url;
    el.classList.add("show");
  }, 900);
}
function tick() {
  const d = new Date();
  $("clock").textContent = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  $("date").textContent = d.toLocaleDateString([], { weekday: "long", day: "numeric", month: "long" });
}
let clockTimer = 0;
function startNight() {
  if (night.classList.contains("on") || dlg.open) return;
  buildSky(); tick(); nightStart = performance.now(); current = null;
  night.classList.add("on"); night.setAttribute("aria-hidden", "false");
  clockTimer = setInterval(tick, 1000); showPick(); pickTimer = setInterval(showPick, 16000);
  raf = requestAnimationFrame(frame);
}
function stopNight() {
  night.classList.remove("on"); night.setAttribute("aria-hidden", "true");
  clearInterval(clockTimer); clearInterval(pickTimer); setTimeout(() => cancelAnimationFrame(raf), 1500);
  armIdle();
}
let idleTimer = 0;
function armIdle() { clearTimeout(idleTimer); idleTimer = setTimeout(startNight, IDLE_MS); }
$("nightBtn").onclick = startNight;

/* wake on any input except tiny mouse jitter, and never right after starting */
let lx = 0, ly = 0;
const wake = (e) => {
  if (!night.classList.contains("on")) return armIdle();
  if (performance.now() - nightStart < 900) return;
  if (e.type === "pointermove" && Math.hypot(e.clientX - lx, e.clientY - ly) < 12) return;
  if (e.target.closest && e.target.closest("#pick") && e.type === "pointerdown") return;  // let the link open
  stopNight();
};
document.addEventListener("pointermove", (e) => { wake(e); lx = e.clientX; ly = e.clientY; });
for (const ev of ["pointerdown", "keydown", "scroll", "touchstart"]) document.addEventListener(ev, wake, { passive: true });

/* ---------- keyboard ---------- */
document.addEventListener("keydown", (e) => {
  if (night.classList.contains("on") || dlg.open || e.metaKey || e.ctrlKey || e.altKey) return;
  const el = document.activeElement, typing = /INPUT|TEXTAREA|SELECT/.test(el.tagName);
  if (e.key === "Escape" && el === $("q")) { $("q").value = ""; render(); $("q").blur(); return; }
  if (typing) return;
  if (e.key === "/") { e.preventDefault(); $("q").focus(); }
  else if (e.key === "n") { e.preventDefault(); openAdd(); }
  else if (e.key === "i") startNight();
  else if (e.key === "j" || e.key === "k") {
    const links = [...document.querySelectorAll("#list .t")], i = links.indexOf(el);
    links[Math.min(Math.max(i + (e.key === "j" ? 1 : -1), 0), links.length - 1)]?.focus();
  }
});
$("q").addEventListener("input", render);
$("sort").addEventListener("change", render);

/* ---------- shop: search the web, bookmark results, read prices from each page ---------- */
let shopData = { country: "", currency: "", items: [] }, results = [], peekRun = 0, located = false;
const money = (v, c) => v == null ? "?" : `${v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ${c || ""}`.trim();
const mk = (tag, props, ...kids) => { const n = Object.assign(document.createElement(tag), props); n.append(...kids); return n; };
function setView(shop) {
  $("linksView").hidden = shop; $("shopView").hidden = !shop;
  $("tabLinks").classList.toggle("on", !shop); $("tabShop").classList.toggle("on", shop);
  if (shop) loadShop();
}
$("tabLinks").onclick = () => setView(false); $("tabShop").onclick = () => setView(true);
function sshow(msg, bad) { $("sstatus").textContent = msg; $("sstatus").className = bad ? "err" : ""; }
function syncSettings() {
  $("cc").value = shopData.country || ""; $("cur").value = shopData.currency || "";
  const when = shopData.rates_at ? new Date(shopData.rates_at * 1000).toLocaleDateString() : "";
  $("ratenote").textContent = !shopData.currency ? "" : !shopData.rates_at ? "Exchange rates could not be loaded, so prices are shown as published."
    : !shopData.rates_ok ? `No exchange rate for ${shopData.currency}.` : `Rates from ${when}.`;
}
async function loadShop() {
  try { shopData = await (await fetch("/api/shop")).json(); } catch { sshow("Could not reach the local server.", true); return; }
  syncSettings(); renderShop(); renderResults();
  if (shopData.auto_locate && !located) { located = true; await shopCall("locate", {}, "Finding your country and currency…"); }
}
async function shopCall(op, body, busy) {
  sshow(busy || "Working. Sites are read one at a time, politely, so this can take a few seconds.");
  try { const r = await api("/api/shop/" + op, body);
    if (r.ok) { if (r.items) { shopData = r; syncSettings(); renderShop(); renderResults(); } sshow(""); return r; }
    sshow(r.message, true);
  } catch { sshow("Could not reach the local server.", true); }
  return null;
}
function spark(h) {
  const ns = "http://www.w3.org/2000/svg", s = document.createElementNS(ns, "svg");
  if (h.length < 2) return null;
  const ys = h.map((p) => p[1]), lo = Math.min(...ys), hi = Math.max(...ys), span = hi - lo || 1;
  const pl = document.createElementNS(ns, "polyline");
  pl.setAttribute("points", h.map((p, i) => `${(i / (h.length - 1)) * 100},${22 - ((p[1] - lo) / span) * 20}`).join(" "));
  s.setAttribute("viewBox", "0 -1 100 24"); s.setAttribute("preserveAspectRatio", "none"); s.append(pl); return s;
}

/* search results */
$("searchForm").onsubmit = async (e) => {
  e.preventDefault();
  const q = $("sq").value.trim(), kind = $("sk").value; if (!q) return;
  $("sgo").disabled = true;
  if (/^https?:\/\//i.test(q)) {                                   // an address: watch that page directly
    if (await shopCall("add", { url: q, kind })) $("sq").value = "";
    $("sgo").disabled = false; return;
  }
  const r = await shopCall("search", { query: q, kind }, "Searching…");
  $("sgo").disabled = false;
  if (!r) return;
  results = r.results.filter((x) => safeUrl(x.url)).map((x) => ({ ...x, kind, query: q }));
  if (!results.length) sshow("No results. Try different words.", true);
  renderResults(); peekAll();
};
async function peekAll() {                                          // read each result's price, three at a time
  const run = ++peekRun, queue = results.filter((r) => !r.peek);
  const worker = async () => {
    for (let r; (r = queue.shift()); ) {
      if (run !== peekRun) return;
      try { const p = await api("/api/shop/peek", { url: r.url }); r.peek = p.ok ? p : { error: p.message }; }
      catch { r.peek = { error: "Could not check this page." }; }
      if (run === peekRun) renderResults();
    }
  };
  await Promise.all([worker(), worker(), worker()]);
}
function renderResults() {
  $("resultsBox").hidden = !results.length;
  const saved = new Set(shopData.items.map((i) => i.url));
  $("results").replaceChildren(...results.map((r) => {
    const left = mk("div", {}, mk("a", { className: "t", textContent: r.title, href: r.url, target: "_blank", rel: "noopener noreferrer" }),
      mk("span", { className: "host", textContent: hostOf(r.url) }));
    if (r.snippet) left.append(mk("p", { className: "desc", textContent: r.snippet }));
    const right = mk("div", { className: "price" }), p = r.peek, note = (t) => right.append(mk("small", { textContent: t }));
    if (!p) note("Checking price…");
    else if (p.error) note(p.error);
    else if (p.price == null) note("No price published");
    else { right.append(money(p.price, p.currency)); if (p.converted != null) note(`≈ ${money(p.converted, p.display_currency)}`); }
    const done = saved.has(r.url);
    const b = mk("button", { className: done ? "quiet" : "primary", textContent: done ? "Saved" : "Bookmark", disabled: done });
    b.onclick = async () => {
      b.disabled = true;
      await shopCall("bookmark", { url: r.url, title: r.title, kind: r.kind, query: r.query }, "Saving. The page is read once for its price, so this can take a few seconds.");
      renderResults();
    };
    right.append(mk("div", { className: "act" }, b));
    return mk("li", {}, left, right);
  }));
}

/* saved bookmarks */
const dayLabel = (ts) => {
  const d = new Date(ts * 1000), t = new Date(), y = new Date(); y.setDate(t.getDate() - 1);
  const same = (a, b) => a.toDateString() === b.toDateString();
  return same(d, t) ? "Today" : same(d, y) ? "Yesterday"
    : d.toLocaleDateString(undefined, { weekday: "long", day: "numeric", month: "long", year: d.getFullYear() === t.getFullYear() ? undefined : "numeric" });
};
const sortKey = (i) => { const c = i.converted; return (c ? (c.landed ?? c.price) : (i.landed ?? i.price)) ?? 1e15; };
function renderShop() {
  const kind = $("sf").value, sort = $("ssort").value, prev = $("scol").value;
  const cols = [...new Set(shopData.items.map((i) => i.query).filter(Boolean))].sort();
  $("scol").replaceChildren(new Option("All searches", ""), ...cols.map((c) => new Option(c, c)));
  $("scol").value = cols.includes(prev) ? prev : "";
  const col = $("scol").value;
  const items = shopData.items.filter((i) => (!kind || i.kind === kind) && (!col || i.query === col))
    .sort(sort === "price" ? (a, b) => sortKey(a) - sortKey(b) : (a, b) => b.saved_at - a.saved_at);
  const rows = []; let day = "";
  for (const i of items) {
    if (sort === "new" && dayLabel(i.saved_at) !== day) { day = dayLabel(i.saved_at); rows.push(mk("li", { className: "day", textContent: day })); }
    rows.push(shopRow(i));
  }
  $("shopList").replaceChildren(...(rows.length ? rows : [mk("li", { className: "empty", textContent:
    shopData.items.length ? "Nothing matches these filters." : "Nothing saved yet. Search above and bookmark the results you like." })]));
}
function shopRow(i) {
  const li = mk("li"), left = mk("div"), right = mk("div", { className: "price" });
  left.append(mk("a", { className: "t", textContent: i.name || i.url, href: i.url, target: "_blank", rel: "noopener noreferrer" }), " ",
    mk("span", { className: "kind", textContent: i.kind }), " ", ...(i.query ? [mk("span", { className: "kind", textContent: i.query })] : []),
    mk("span", { className: "host", textContent: i.seller || hostOf(i.url) }));
  right.append(money(i.price, i.currency));
  const c = i.converted;
  if (c) right.append(mk("small", { textContent: `≈ ${money(c.price, c.currency)}` }));
  if (c && c.landed != null) right.append(mk("small", { textContent: `≈ ${money(c.landed, c.currency)} with shipping` }));
  else if (i.landed != null) right.append(mk("small", { textContent: `${money(i.landed, i.currency)} with shipping` }));
  li.append(left, right);
  const f = mk("div", { className: "facts" });
  const cc = shopData.country, s = i.ship || {};
  const fact = (t, cls) => f.append(mk("span", { textContent: t, className: cls || "" }));
  fact(`Saved ${new Date(i.saved_at * 1000).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })}`);
  if (i.price != null) fact(s.status === "ok" ? (s.cost === 0 ? `Free shipping to ${cc}` : `Shipping to ${cc}: ${money(s.cost, s.currency)}`)
    : s.status === "not_listed" ? `This shop does not list shipping to ${cc}`
    : s.status === "unknown" ? "Shipping is not published on this page. Check at checkout." : "Set your country to see shipping");
  if (i.range && (i.min || i.max)) fact({ in: "Within your range", below: "Below your range", above: "Above your range" }[i.range], i.range);
  if (i.min || i.max) fact(`Range ${i.min ?? 0} to ${i.max ?? "any"}`);
  if (i.lowest != null && i.price != null) fact(i.price <= i.lowest ? "Lowest price seen" : `Lowest seen ${money(i.lowest, i.currency)}`);
  if (i.availability) fact(i.availability.replace(/([a-z])([A-Z])/g, "$1 $2"));
  const t = i.trust || {}; if (i.price != null) fact("Checks: " + [t.https ? "secure connection" : "no https", t.structured_data ? "publishes product data" : "no product data", t.return_policy ? "return policy listed" : "no return policy listed"].join(", "));
  const sp = spark(i.history || []); if (sp) f.append(sp);
  const rf = mk("button", { className: "quiet", textContent: "Refresh" });
  rf.onclick = () => shopCall("refresh", { id: i.id });
  const rm = mk("button", { className: "quiet del", textContent: "Remove" });
  rm.onclick = () => confirm("Remove this bookmark?") && shopCall("remove", { id: i.id });
  f.append(rf, rm); li.append(f);
  if (i.error) li.append(mk("div", { className: "err-line", textContent: i.error }));
  return li;
}
$("cc").onchange = () => shopCall("settings", { country: $("cc").value, currency: "" });   // new country picks its usual currency
$("cur").onchange = () => shopCall("settings", { country: $("cc").value, currency: $("cur").value });
$("sf").onchange = $("scol").onchange = $("ssort").onchange = renderShop;
$("srefresh").onclick = () => shopCall("refresh", {});

load().then(() => { if (incoming) openAdd(incoming, params.get("title") || ""); });
armIdle();