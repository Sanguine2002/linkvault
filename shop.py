"""shop.py - web search, bookmarks and a polite price reader for shops, food and travel.

You type what you want; a search provider returns pages; you bookmark the ones you like.
Each bookmark keeps the date and time it was saved, its kind (product, food, travel) and the
search it came from, so the list can be browsed by day or filtered later.

Prices, currency, availability and (when published) shipping are read from what each page
says about itself (schema.org JSON-LD and Open Graph tags). The reader obeys robots.txt,
identifies itself, waits between requests to the same site, never logs in, and checks every
redirect hop and every connection against private addresses. Pages that load prices with
JavaScript, or publish no data, are reported as such rather than guessed at.

Search needs a provider (there is no legitimate keyless one). Set ONE of:
    LINKVAULT_BRAVE_KEY    API key from https://api-dashboard.search.brave.com
    LINKVAULT_SEARXNG_URL  base URL of a SearXNG instance with JSON output enabled
Location comes from ipwho.is (country only) and rates from open.er-api.com, both without keys.
"""
import html as _html
import http.client, ipaddress, json, os, re, socket, ssl, threading, time
import urllib.error, urllib.parse, urllib.request, urllib.robotparser
from html.parser import HTMLParser

UA = "linkvault-pricewatch/1.0 (personal price tracker)"
MAX_BYTES, HOST_DELAY, KINDS = 1_500_000, 2.0, ("product", "food", "travel")
MAX_HOPS, ROBOTS_TTL, RATES_TTL, PEEK_TTL = 4, 3600, 12 * 3600, 600
ALLOW_PRIVATE = False  # tests only
PRIVATE_MSG = "That address points to a private network."
SEARCH_HINT = {"product": "buy", "food": "menu", "travel": "book"}
SETUP_MSG = ("Search needs a provider. Set LINKVAULT_BRAVE_KEY (key from api-dashboard.search.brave.com) "
             "or LINKVAULT_SEARXNG_URL, then restart vaultkit.")

# country -> currency (the free location service no longer returns currency)
CURRENCY = {c: "EUR" for c in "AT BE BG CY DE EE ES FI FR GR HR IE IT LT LU LV MT NL PT SI SK".split()}
CURRENCY.update(US="USD", GB="GBP", KE="KES", UG="UGX", TZ="TZS", RW="RWF", ET="ETB", NG="NGN", GH="GHS", ZA="ZAR",
                EG="EGP", MA="MAD", IN="INR", CN="CNY", JP="JPY", KR="KRW", AU="AUD", NZ="NZD", CA="CAD", MX="MXN",
                BR="BRL", AR="ARS", CH="CHF", SE="SEK", NO="NOK", DK="DKK", PL="PLN", CZ="CZK", TR="TRY", AE="AED",
                SA="SAR", IL="ILS", SG="SGD", MY="MYR", TH="THB", ID="IDR", PH="PHP", VN="VND", PK="PKR", BD="BDT")

_last_hit, _hit_lock = {}, threading.Lock()
_robots, _peeks = {}, {}
_rates_failed_at = 0.0


# ---------------- reading what a page says about itself ----------------
class _Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ld, self.meta, self.title, self._in, self._t = [], {}, "", None, False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "script" and "ld+json" in (a.get("type") or "").lower():
            self._in = []
        elif tag == "meta" and a.get("content"):
            self.meta[(a.get("property") or a.get("name") or "").lower()] = a["content"]
        elif tag == "title":
            self._t = True

    def handle_endtag(self, tag):
        if tag == "script" and self._in is not None:
            self.ld.append("".join(self._in)); self._in = None
        elif tag == "title":
            self._t = False

    def handle_data(self, d):
        if self._in is not None: self._in.append(d)
        elif self._t: self.title += d


def _walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values(): yield from _walk(v)
    elif isinstance(o, list):
        for v in o: yield from _walk(v)


def _list(v): return v if isinstance(v, list) else ([] if v is None else [v])
def _types(n): return {str(t).lower() for t in _list(n.get("@type"))}


def _num(v):
    try: return float(re.sub(r"[^\d.]", "", str(v)))
    except ValueError: return None


def _country(v):
    v = v.get("name") or v.get("addressCountry") if isinstance(v, dict) else v
    return str(v).strip().upper()[:2] if v else None


def extract(html, url=""):
    """Pure function: HTML in, what the page says about itself out."""
    p = _Page(); p.feed(html)
    nodes = []
    for raw in p.ld:
        try: nodes += list(_walk(json.loads(raw)))
        except ValueError: pass
    subject = next((n for n in nodes if "offers" in n), None)
    offer = None
    if subject:
        offers = [o for o in _list(subject["offers"]) if isinstance(o, dict)]
        offer = next((o for o in offers if o.get("price") or o.get("lowPrice")), offers[0] if offers else None)
    elif (o := next((n for n in nodes if _types(n) & {"offer", "aggregateoffer"}), None)):
        offer = o
    m = p.meta
    price = cur = None
    if offer:
        spec = next((s for s in _list(offer.get("priceSpecification")) if isinstance(s, dict)), {})
        price = _num(offer.get("price") or offer.get("lowPrice") or spec.get("price"))
        cur = offer.get("priceCurrency") or spec.get("priceCurrency")
    if price is None:
        price = _num(m.get("product:price:amount") or m.get("og:price:amount"))
        cur = cur or m.get("product:price:currency") or m.get("og:price:currency")
    ship = []
    for d in _list((offer or {}).get("shippingDetails")):
        if not isinstance(d, dict): continue
        rate = d.get("shippingRate") or {}
        dest = [c for c in map(_country, _list(d.get("shippingDestination") and
                [x.get("addressCountry", x) if isinstance(x, dict) else x for x in _list(d["shippingDestination"])])) if c]
        ship.append({"countries": dest, "cost": _num(rate.get("value")) if isinstance(rate, dict) else None,
                     "currency": rate.get("currency") if isinstance(rate, dict) else None})
    seller = ((offer or {}).get("seller") or {})
    host = urllib.parse.urlsplit(url).hostname or ""
    return {"name": ((subject or {}).get("name") or m.get("og:title") or p.title or host).strip()[:200],
            "price": price, "currency": cur, "shipping": ship,
            "availability": str((offer or {}).get("availability", "")).rsplit("/", 1)[-1] or None,
            "seller": (seller.get("name") if isinstance(seller, dict) else str(seller)) or host,
            "trust": {"https": url.startswith("https://"), "structured_data": bool(subject or offer),
                      "return_policy": bool((offer or {}).get("hasMerchantReturnPolicy") or (subject or {}).get("hasMerchantReturnPolicy"))}}


# ---------------- safe networking ----------------
def _blocked(ip):
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
            or ip.is_multicast or ip.is_unspecified)


def _resolve(host, port):
    try: infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror: raise ValueError("Could not find that website.") from None
    if not ALLOW_PRIVATE and any(_blocked(ipaddress.ip_address(i[4][0].split("%")[0])) for i in infos):
        raise ValueError(PRIVATE_MSG)
    return infos


def _safe_socket(host, port, timeout):
    """Connects only to addresses that passed the check, at the moment of connecting (no DNS-rebinding gap)."""
    err = None
    for fam, typ, proto, _, addr in _resolve(host, port):
        s = socket.socket(fam, typ, proto); s.settimeout(timeout)
        try: s.connect(addr); return s
        except OSError as e: s.close(); err = e
    raise err or OSError("no address to connect to")


class _HTTP(http.client.HTTPConnection):
    def connect(self): self.sock = _safe_socket(self.host, self.port, self.timeout)


class _HTTPS(http.client.HTTPSConnection):
    def connect(self):
        raw = _safe_socket(self.host, self.port, self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req): return self.do_open(_HTTP, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req): return self.do_open(_HTTPS, req, context=ssl.create_default_context())


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k): return None  # we follow redirects ourselves, checking every hop


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _HTTPHandler, _HTTPSHandler, _NoRedirect)


def _check_url(url):
    s = urllib.parse.urlsplit(url.strip())
    if s.scheme not in ("http", "https") or not s.hostname: raise ValueError("Enter a full http or https address.")
    _resolve(s.hostname, s.port or (443 if s.scheme == "https" else 80))
    return s


def _wait(netloc):
    """Reserve the next slot for this host, so parallel requests to one site still queue up."""
    with _hit_lock:
        now = time.time(); slot = max(now, _last_hit.get(netloc, 0) + HOST_DELAY); _last_hit[netloc] = slot
    if slot > now: time.sleep(slot - now)


def _get(url, accept, *, polite, limit=MAX_BYTES):
    """GET that follows up to MAX_HOPS redirects. Each hop re-checks scheme, address and (for pages) robots.txt."""
    for _ in range(MAX_HOPS + 1):
        s = _check_url(url)
        if polite:
            _allowed(url, s); _wait(s.netloc)
        try:
            with _OPENER.open(urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept}), timeout=12) as r:
                if polite and "html" not in (r.headers.get("Content-Type") or ""): raise ValueError("That address is not a web page.")
                return r.headers, r.read(limit)
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location") if e.code in (301, 302, 303, 307, 308) else None
            if not loc: raise
            e.close(); url = urllib.parse.urljoin(url, loc)
    raise ValueError("The site redirected too many times.")


def _allowed(url, s):
    key = f"{s.scheme}://{s.netloc}".lower()
    hit = _robots.get(key)
    if hit is None or time.time() > hit[0]:
        rp, ttl = urllib.robotparser.RobotFileParser(), ROBOTS_TTL
        try:
            _, body = _get(key + "/robots.txt", "text/plain", polite=False)
            rp.parse(body.decode("utf-8", "replace").splitlines())
        except urllib.error.HTTPError as e:
            if e.code in (404, 410): rp.parse([])
            else: rp.parse(["User-agent: *", "Disallow: /"]); ttl = 300  # unreadable: assume no, but look again soon
        except OSError:
            raise ValueError("Could not read the site's robots.txt, so it was not fetched.") from None
        hit = _robots[key] = (time.time() + ttl, rp)
    if not hit[1].can_fetch(UA, url): raise ValueError("The site's robots.txt asks automated tools not to read this page.")


def fetch(url):
    try: headers, body = _get(url, "text/html", polite=True)
    except urllib.error.HTTPError as e: raise ValueError(f"The site answered {e.code}.") from None
    except OSError as e: raise ValueError(f"Could not reach the site ({getattr(e, 'reason', e)}).") from None
    try: return body.decode(headers.get_content_charset() or "utf-8", "replace")
    except LookupError: return body.decode("utf-8", "replace")


def peek(url):
    """Read one page's published data, cached for a few minutes so Bookmark does not fetch it twice."""
    hit = _peeks.get(url)
    if hit and time.time() - hit[0] < PEEK_TTL: return hit[1]
    info = extract(fetch(url), url)
    _peeks[url] = (time.time(), info)
    for k in sorted(_peeks, key=lambda k: _peeks[k][0])[:-200]: del _peeks[k]
    return info


# ---------------- JSON services: search, location, rates ----------------
def _json(url, headers=None, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r: return json.loads(r.read(2_000_000))


def _text(s, n=240): return " ".join(_html.unescape(re.sub(r"<[^>]+>", "", str(s or ""))).split())[:n]


def _brave(q, key, cc):
    base = {"q": q, "count": 10, "safesearch": "moderate"}
    hdr = {"X-Subscription-Token": key}
    try: d = _json("https://api.search.brave.com/res/v1/web/search?" + urllib.parse.urlencode({**base, **({"country": cc} if cc else {})}), hdr)
    except urllib.error.HTTPError as e:
        if e.code != 422 or not cc: raise
        d = _json("https://api.search.brave.com/res/v1/web/search?" + urllib.parse.urlencode(base), hdr)  # country not supported by Brave
    return [{"title": r.get("title"), "url": r.get("url"), "snippet": r.get("description")} for r in (d.get("web") or {}).get("results") or []]


def _searxng(q, base):
    d = _json(base.rstrip("/") + "/search?" + urllib.parse.urlencode({"q": q, "format": "json"}))
    return [{"title": r.get("title"), "url": r.get("url"), "snippet": r.get("content")} for r in d.get("results") or []]


def search(query, kind="product", country=""):
    q = " ".join(str(query).split())[:200]
    if len(q) < 2: raise ValueError("Type what you are looking for.")
    kind = kind if kind in KINDS else "product"
    full = f"{q} {SEARCH_HINT[kind]}"
    key, sx = os.environ.get("LINKVAULT_BRAVE_KEY", "").strip(), os.environ.get("LINKVAULT_SEARXNG_URL", "").strip()
    if not (key or sx): raise ValueError(SETUP_MSG)
    try: raw = _brave(full, key, country) if key else _searxng(full, sx)
    except urllib.error.HTTPError as e:
        raise ValueError({401: "The search provider rejected the key.", 403: "The search provider refused the request (for SearXNG, enable the json format).",
                          429: "The search limit has been reached. Try again later."}.get(e.code, f"The search provider answered {e.code}.")) from None
    except (OSError, ValueError, AttributeError):
        raise ValueError("Could not get results from the search provider.") from None
    out, seen = [], set()
    for r in raw:
        u = str(r.get("url") or "").split("#")[0]
        sp = urllib.parse.urlsplit(u)
        if sp.scheme not in ("http", "https") or not sp.hostname or u in seen: continue
        seen.add(u); out.append({"title": _text(r.get("title"), 160) or sp.hostname, "url": u, "snippet": _text(r.get("snippet"))})
    return out[:10]


def locate(store):
    """Country from the caller's IP address (one request to ipwho.is); currency from the country."""
    try: d = _json("https://ipwho.is/?fields=success,country_code")
    except (OSError, ValueError): raise ValueError("Could not work out your location. Type your country instead.") from None
    cc = clean_country(d.get("country_code") or "")
    if not d.get("success") or not cc: raise ValueError("Could not work out your location. Type your country instead.")
    store["country"], store["currency"] = cc, CURRENCY.get(cc, "")


def ensure_rates(store):
    """Refresh cached exchange rates when older than 12 hours. Never raises; True if the store changed."""
    global _rates_failed_at
    r = store.get("rates") or {}
    if r.get("rates") and time.time() - r.get("at", 0) < RATES_TTL: return False
    if time.time() - _rates_failed_at < 600: return False
    try:
        d = _json("https://open.er-api.com/v6/latest/USD")
        rates = {k: float(v) for k, v in d["rates"].items() if isinstance(v, (int, float)) and v > 0}
        if d.get("result") != "success" or not rates: raise ValueError
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        _rates_failed_at = time.time(); return False
    store["rates"] = {"at": int(time.time()), "rates": rates}
    return True


def convert(amount, src, dst, rates):
    if amount is None or not src or not dst: return None
    src, dst = src.upper(), dst.upper()
    if src == dst: return amount
    try: return round(amount / rates[src] * rates[dst], 2)
    except (KeyError, ZeroDivisionError, TypeError): return None


# ---------------- store ----------------
def load_store(path):
    try:
        with open(path, encoding="utf-8") as f: d = json.load(f)
    except (OSError, ValueError): d = {}
    return {"country": d.get("country", ""), "currency": d.get("currency", ""), "rates": d.get("rates") or {},
            "no_auto": bool(d.get("no_auto")), "items": d.get("items", [])}


def save_store(path, store):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f: json.dump(store, f, indent=2); f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)


def _find(store, item_id):
    for it in store["items"]:
        if it["id"] == item_id: return it
    raise ValueError("That item no longer exists.")


def _apply(item, cached=False):
    try:
        info = peek(item["url"]) if cached else extract(fetch(item["url"]), item["url"]); item["error"] = None
    except ValueError as e:
        item["error"] = str(e); item["checked_at"] = int(time.time()); return
    if info["price"] is None:
        item["error"] = "No price found. The page may load prices with JavaScript, which this tool does not run."
    item.update({k: info[k] for k in ("name", "price", "currency", "shipping", "availability", "seller", "trust")})
    item["checked_at"] = now = int(time.time())
    h = item.setdefault("history", [])
    if info["price"] is not None and (not h or h[-1][1] != info["price"] or now - h[-1][0] > 21600):
        h.append([now, info["price"]]); del h[:-60]


def _new_item(url, kind, query, name=""):
    now = time.time()
    return {"id": f"{int(now * 1000):x}", "url": url, "kind": kind, "query": query[:80], "saved_at": int(now),
            "name": name[:200], "min": None, "max": None, "history": []}


def _check_new(store, url, kind):
    if kind not in KINDS: raise ValueError("Pick product, food or travel.")
    if any(i["url"] == url for i in store["items"]): raise ValueError("You already saved that page.")


def add_item(store, url, kind, lo=None, hi=None):
    """Watch a page by its address. Pages that cannot be reached or are not allowed are not saved."""
    url = url.strip(); _check_url(url); _check_new(store, url, kind)
    item = _new_item(url, kind, ""); item["min"], item["max"] = _num(lo), _num(hi)
    _apply(item)
    if not item["name"]: raise ValueError(item.get("error") or "Could not read that page.")  # unreachable or not allowed: don't save
    store["items"].append(item)


def bookmark(store, url, title, kind, query):
    """Save a search result. Always saved, even if its price cannot be read (the reason is shown)."""
    url = url.strip(); sp = urllib.parse.urlsplit(url)
    if sp.scheme not in ("http", "https") or not sp.hostname: raise ValueError("Enter a full http or https address.")
    _check_new(store, url, kind)
    item = _new_item(url, kind, " ".join(query.split()).lower(), _text(title, 200) or sp.hostname)
    _apply(item, cached=True)
    store["items"].append(item)


def refresh(store, item_id=None):
    for it in ([_find(store, item_id)] if item_id else store["items"]): _apply(it)


def remove(store, item_id): store["items"].remove(_find(store, item_id))
def clean_country(c): return c.strip().upper() if re.fullmatch(r"[A-Za-z]{2}", (c or "").strip()) else ""


def set_settings(store, country, currency):
    store["country"] = clean_country(country)
    cur = (currency or "").strip().upper()
    store["currency"] = cur if re.fullmatch(r"[A-Z]{3}", cur) else CURRENCY.get(store["country"], "")
    store["no_auto"] = True  # the person chose; do not auto-detect again


def _saved_at(it):
    if it.get("saved_at"): return it["saved_at"]
    try: return int(it["id"], 16) // 1000  # items from before saved_at existed
    except (KeyError, ValueError): return 0


def view(store):
    """Adds the figures the page shows: shipping to your country, landed total, range status, converted prices."""
    out, cc, cur = [], store["country"], (store.get("currency") or "").upper()
    rates = (store.get("rates") or {}).get("rates") or {}
    for it in store["items"]:
        v = dict(it); sh = it.get("shipping") or []
        hit = next((s for s in sh if cc and cc in s["countries"]), None)
        if not cc: v["ship"] = {"status": "no_country"}
        elif hit and hit["cost"] is not None: v["ship"] = {"status": "ok", "cost": hit["cost"], "currency": hit["currency"]}
        elif sh and any(s["countries"] for s in sh): v["ship"] = {"status": "not_listed"}
        else: v["ship"] = {"status": "unknown"}
        s, p = v["ship"], it.get("price")
        v["landed"] = round(p + s["cost"], 2) if p is not None and s["status"] == "ok" and s["currency"] == it.get("currency") else None
        basis = v["landed"] if v["landed"] is not None else p
        v["range"] = None if basis is None else "below" if it.get("min") and basis < it["min"] else "above" if it.get("max") and basis > it["max"] else "in"
        hist = [h[1] for h in it.get("history", [])]
        v["lowest"] = min(hist) if hist else None
        v["saved_at"] = _saved_at(it)
        v["converted"], src = None, (it.get("currency") or "").upper()
        if cur and src and src != cur and p is not None:
            cp = convert(p, src, cur, rates)
            if cp is not None:
                v["converted"] = {"price": cp, "currency": cur, "landed": convert(v["landed"], src, cur, rates)}
        out.append(v)
    return {"country": cc, "currency": cur, "auto_locate": not cc and not store.get("no_auto"),
            "rates_at": (store.get("rates") or {}).get("at"), "rates_ok": not cur or cur in rates, "items": out}


def peek_view(store, url):
    """What the results list shows for one search result: its price, and that price in your currency."""
    i = peek(url)
    cur, rates = (store.get("currency") or "").upper(), (store.get("rates") or {}).get("rates") or {}
    src = (i["currency"] or "").upper()
    conv = convert(i["price"], src, cur, rates) if cur and src and src != cur else None
    return {"price": i["price"], "currency": i["currency"], "converted": conv, "display_currency": cur,
            "availability": i["availability"], "seller": i["seller"]}