"""Run: python -m unittest test_shop -v   (no internet needed: local servers and mocked services)"""
import json, tempfile, threading, time, unittest, urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import shop

PAGE = """<html><head><title>Shoe</title><script type="application/ld+json">
{"@type":"Product","name":"Trail Shoe","offers":{"@type":"Offer","price":"120.00","priceCurrency":"USD",
"availability":"https://schema.org/InStock","shippingDetails":[{"shippingRate":{"value":"10","currency":"USD"},
"shippingDestination":{"addressCountry":"KE"}}]}}</script></head><body>hi</body></html>"""


class H(BaseHTTPRequestHandler):
    robots_hits = 0
    other_port = 0
    def log_message(self, *a): pass
    def do_GET(self):
        p = self.path
        if p == "/robots.txt":
            H.robots_hits += 1
            if self.headers.get("Host", "").startswith("127.0.0.1") and getattr(H, "deny", False):
                return self.reply(200, "User-agent: *\nDisallow: /secret\n", "text/plain")
            return self.reply(404, "no", "text/plain")
        if p == "/bounce": return self.redirect("/ok")
        if p == "/loop": return self.redirect("/loop")
        if p == "/toprivate": return self.redirect(f"http://127.0.0.2:{H.other_port}/ok")
        if p in ("/ok", "/secret"): return self.reply(200, PAGE, "text/html; charset=utf-8")
        self.reply(404, "nope", "text/plain")
    def reply(self, code, body, ctype):
        raw = body.encode(); self.send_response(code); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
    def redirect(self, to):
        self.send_response(302); self.send_header("Location", to); self.send_header("Content-Length", "0"); self.end_headers()


def serve(host):
    srv = HTTPServer((host, 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start(); return srv


class Net(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.a, cls.b = serve("127.0.0.1"), serve("127.0.0.2")
        H.other_port = cls.b.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.a.server_address[1]}"
        cls._blocked, cls._delay = shop._blocked, shop.HOST_DELAY
        shop._blocked = lambda ip: str(ip) != "127.0.0.1"   # pretend only 127.0.0.1 is a public address
        shop.HOST_DELAY = 0

    @classmethod
    def tearDownClass(cls):
        shop._blocked, shop.HOST_DELAY = cls._blocked, cls._delay
        cls.a.shutdown(); cls.b.shutdown()

    def setUp(self): shop._robots.clear(); shop._peeks.clear(); H.robots_hits = 0; H.deny = False

    def test_follows_redirect_and_reads_price(self):
        info = shop.extract(shop.fetch(self.base + "/bounce"), self.base)
        self.assertEqual((info["price"], info["currency"]), (120.0, "USD"))

    def test_redirect_to_private_address_is_refused(self):
        with self.assertRaisesRegex(ValueError, "private"): shop.fetch(self.base + "/toprivate")

    def test_direct_private_address_is_refused_at_connect(self):
        with self.assertRaisesRegex(ValueError, "private"): shop._safe_socket("127.0.0.2", H.other_port, 2)

    def test_redirect_loop_stops(self):
        with self.assertRaisesRegex(ValueError, "too many"): shop.fetch(self.base + "/loop")

    def test_robots_is_cached_per_host(self):
        shop.fetch(self.base + "/ok"); shop.fetch(self.base + "/bounce"); shop.fetch(self.base + "/ok")
        self.assertEqual(H.robots_hits, 1)

    def test_robots_disallow_is_respected(self):
        H.deny = True
        with self.assertRaisesRegex(ValueError, "robots"): shop.fetch(self.base + "/secret")
        self.assertTrue(shop.fetch(self.base + "/ok"))

    def test_bookmark_keeps_page_when_robots_blocks_price(self):
        H.deny = True; st = {"items": [], "country": "KE", "currency": "KES"}
        shop.bookmark(st, self.base + "/secret", "<b>Secret</b> shoe", "product", "Trail  Shoes")
        it = st["items"][0]
        self.assertEqual((it["name"], it["query"], it["kind"]), ("Secret shoe", "trail shoes", "product"))
        self.assertIn("robots", it["error"]); self.assertGreater(it["saved_at"], 0)

    def test_bookmark_reads_price_and_converts(self):
        st = {"items": [], "country": "KE", "currency": "KES", "rates": {"rates": {"USD": 1, "KES": 130.0}}}
        shop.bookmark(st, self.base + "/ok", "Trail Shoe", "product", "shoes")
        v = shop.view(st)["items"][0]
        self.assertEqual(v["price"], 120.0); self.assertEqual(v["landed"], 130.0)
        self.assertEqual(v["converted"], {"price": 15600.0, "currency": "KES", "landed": 16900.0})
        with self.assertRaisesRegex(ValueError, "already"): shop.bookmark(st, self.base + "/ok", "x", "product", "shoes")

    def test_peek_view_converts(self):
        st = {"currency": "KES", "rates": {"rates": {"USD": 1, "KES": 130.0}}}
        pv = shop.peek_view(st, self.base + "/ok")
        self.assertEqual((pv["price"], pv["converted"], pv["display_currency"]), (120.0, 15600.0, "KES"))


class Services(unittest.TestCase):
    def setUp(self):
        self._json, self.env = shop._json, dict(shop.os.environ)
        shop._rates_failed_at = 0.0

    def tearDown(self):
        shop._json = self._json; shop.os.environ.clear(); shop.os.environ.update(self.env)

    def test_search_cleans_and_filters(self):
        shop.os.environ["LINKVAULT_BRAVE_KEY"] = "k"
        calls = []
        def fake(url, headers=None, timeout=10):
            calls.append(url)
            return {"web": {"results": [
                {"title": "<strong>Trail</strong> &amp; Road", "url": "https://a.com/x#frag", "description": "Good <b>shoes</b>"},
                {"title": "dup", "url": "https://a.com/x"}, {"title": "js", "url": "javascript:alert(1)"},
                {"title": "ftp", "url": "ftp://a.com/f"}, {"title": "", "url": "https://b.com/y"}]}}
        shop._json = fake
        r = shop.search("  trail   shoes ", "product", "KE")
        self.assertEqual([x["url"] for x in r], ["https://a.com/x", "https://b.com/y"])
        self.assertEqual((r[0]["title"], r[0]["snippet"]), ("Trail & Road", "Good shoes"))
        self.assertIn("q=trail+shoes+buy", calls[0]); self.assertIn("country=KE", calls[0])

    def test_brave_retries_without_unsupported_country(self):
        shop.os.environ["LINKVAULT_BRAVE_KEY"] = "k"; seen = []
        def fake(url, headers=None, timeout=10):
            seen.append(url)
            if "country=" in url: raise urllib.error.HTTPError(url, 422, "bad", {}, None)
            return {"web": {"results": [{"title": "t", "url": "https://a.com"}]}}
        shop._json = fake
        self.assertEqual(len(shop.search("shoes", "product", "KE")), 1); self.assertEqual(len(seen), 2)

    def test_search_without_provider_explains_setup(self):
        for k in ("LINKVAULT_BRAVE_KEY", "LINKVAULT_SEARXNG_URL"): shop.os.environ.pop(k, None)
        with self.assertRaisesRegex(ValueError, "provider"): shop.search("shoes")

    def test_search_provider_errors_are_friendly(self):
        shop.os.environ["LINKVAULT_BRAVE_KEY"] = "k"
        def boom(url, headers=None, timeout=10): raise urllib.error.HTTPError(url, 401, "no", {}, None)
        shop._json = boom
        with self.assertRaisesRegex(ValueError, "rejected the key"): shop.search("shoes")

    def test_locate_sets_country_and_currency(self):
        shop._json = lambda *a, **k: {"success": True, "country_code": "ke"}
        st = {}; shop.locate(st); self.assertEqual((st["country"], st["currency"]), ("KE", "KES"))
        shop._json = lambda *a, **k: {"success": False}
        with self.assertRaises(ValueError): shop.locate({})

    def test_rates_cache_and_failure_backoff(self):
        n = []
        def fake(url, headers=None, timeout=10): n.append(1); return {"result": "success", "rates": {"USD": 1, "KES": 129.5}}
        shop._json = fake; st = {}
        self.assertTrue(shop.ensure_rates(st)); self.assertFalse(shop.ensure_rates(st)); self.assertEqual(len(n), 1)
        def down(*a, **k): n.append(1); raise OSError("offline")
        shop._json = down; n.clear(); st2 = {}
        self.assertFalse(shop.ensure_rates(st2)); self.assertFalse(shop.ensure_rates(st2)); self.assertEqual(len(n), 1)

    def test_convert(self):
        r = {"USD": 1, "KES": 130, "EUR": 0.5}
        self.assertEqual(shop.convert(100, "eur", "kes", r), 26000.0)
        self.assertIsNone(shop.convert(100, "XXX", "KES", r)); self.assertEqual(shop.convert(5, "KES", "kes", r), 5)

    def test_settings_pick_currency_from_country(self):
        st = {}; shop.set_settings(st, "ke", ""); self.assertEqual((st["country"], st["currency"], st["no_auto"]), ("KE", "KES", True))
        shop.set_settings(st, "KE", "usd"); self.assertEqual(st["currency"], "USD")
        shop.set_settings(st, "de", ""); self.assertEqual(st["currency"], "EUR")

    def test_old_items_get_a_saved_time_and_store_roundtrips(self):
        old = {"id": format(1_700_000_000_000, "x"), "url": "https://a.com", "kind": "product", "history": []}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "deals.json"; shop.save_store(p, {"country": "KE", "items": [old]})
            st = shop.load_store(p); self.assertEqual(shop.view(st)["items"][0]["saved_at"], 1_700_000_000)
            self.assertTrue(shop.view(st)["auto_locate"] is False)


if __name__ == "__main__":
    unittest.main()