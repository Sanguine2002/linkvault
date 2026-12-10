#!/usr/bin/env python3
"""vaultkit - companion tools for linkvault (read-only, standard library only).

Usage:
    python vaultkit.py check            # test every link in parallel
    python vaultkit.py csv              # export to bookmarks.csv (opens in Excel)
    python vaultkit.py html --open      # build a searchable bookmarks.html page
    python vaultkit.py ui               # open a local web app (search, add, delete)
    python vaultkit.py <command> --help # options for a command

This script only READS links.json. All writing (including from the `ui`
command) is done by running the Rust `linkvault` program, so the two can never
overwrite each other's changes.
"""
import argparse
import csv
import hmac
import html
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import webbrowser

import shop  # price watcher, lives next to this file
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# Make Windows consoles print accents and symbols correctly.
for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass


# --------------------------------------------------------------------------
# Finding and loading the bookmarks
# --------------------------------------------------------------------------
def data_file() -> Path:
    """Same location the Rust program uses (dirs::data_dir)."""
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "linkvault" / "links.json"


def load_bookmarks(path: Path) -> list:
    if not path.exists():
        legacy = Path.home() / ".linkvault" / "links.json"  # linkvault v0.1 location
        if legacy.exists():
            path = legacy
        else:
            sys.exit(f"No bookmarks found at {path}\nAdd one first: linkvault add https://example.com")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as err:
        sys.exit(f"{path} is not valid JSON: {err}")
    if not isinstance(data, list):
        sys.exit(f"{path} does not contain a list of bookmarks.")
    return data


def fmt_date(ts) -> str:
    """Unix seconds -> YYYY-MM-DD. Old bookmarks have 0 and show as blank."""
    if not ts:
        return ""
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


# --------------------------------------------------------------------------
# check: dead-link finder
# --------------------------------------------------------------------------
def _request(url: str, method: str, timeout: float) -> int:
    req = urllib.request.Request(
        url, method=method, headers={"User-Agent": "Mozilla/5.0 (vaultkit link checker)"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status


def check_url(url: str, timeout: float):
    """Return (label, detail). Label is OK, WARN (probably alive) or DEAD."""
    try:
        try:
            status = _request(url, "HEAD", timeout)  # cheap first try
        except urllib.error.HTTPError as err:
            if err.code in (403, 405, 501):  # some servers refuse HEAD
                status = _request(url, "GET", timeout)
            else:
                raise
        return "OK", str(status)
    except urllib.error.HTTPError as err:
        # 401/403/429 usually mean "bot blocked" or "login needed", not "dead".
        label = "WARN" if err.code in (401, 403, 429) else "DEAD"
        return label, f"HTTP {err.code}"
    except Exception as err:  # DNS failure, timeout, TLS error, ...
        return "DEAD", type(err).__name__


def cmd_check(args, bookmarks):
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(lambda b: check_url(b["url"], args.timeout), bookmarks))

    dead = 0
    for i, (b, (label, detail)) in enumerate(zip(bookmarks, results), start=1):
        dead += label == "DEAD"
        print(f"{label:<4} {i}: {b['title']} - {b['url']} ({detail})")
    print(f"\nChecked {len(bookmarks)} bookmarks, {dead} dead.")
    return 3 if dead else 0  # same exit code as `linkvault check`


# --------------------------------------------------------------------------
# csv: export for Excel / Google Sheets
# --------------------------------------------------------------------------
def cmd_csv(args, bookmarks):
    out = Path(args.output)
    # utf-8-sig adds a BOM so Excel on Windows reads accents correctly.
    with out.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["number", "title", "url", "tags", "description", "added"])
        for i, b in enumerate(bookmarks, start=1):
            writer.writerow([i, b["title"], b["url"], "; ".join(b.get("tags", [])),
                             b.get("description", ""), fmt_date(b.get("added_at"))])
    print(f"Wrote {len(bookmarks)} bookmarks to {out.resolve()}")
    return 0


# --------------------------------------------------------------------------
# html: a searchable page, a lightweight "UI" with no extra tools needed
# --------------------------------------------------------------------------
PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>My bookmarks</title>
<style>
  :root { color-scheme: light dark; }
  body { font: 16px/1.5 system-ui, sans-serif; max-width: 52rem; margin: 2rem auto; padding: 0 1rem; }
  input { width: 100%; padding: .6rem .8rem; font-size: 1rem; box-sizing: border-box; }
  li { margin: .8rem 0; list-style: none; }
  .url { font-size: .85rem; opacity: .7; word-break: break-all; }
  .desc { font-size: .9rem; }
  .tag { font-size: .75rem; border: 1px solid currentColor; border-radius: 1rem;
         padding: 0 .5rem; margin-right: .3rem; opacity: .8; }
  ul { padding: 0; }
  #count { opacity: .7; font-size: .9rem; }
</style></head><body>
<h1>My bookmarks</h1>
<input id="q" type="search" placeholder="Search title, URL or tag..." autofocus>
<p id="count"></p>
<ul id="list">
__ROWS__
</ul>
<script>
  const q = document.getElementById("q"), items = [...document.querySelectorAll("#list li")];
  const count = document.getElementById("count");
  function filter() {
    const term = q.value.trim().toLowerCase(); let shown = 0;
    for (const li of items) {
      const hit = li.textContent.toLowerCase().includes(term);
      li.hidden = !hit; shown += hit;
    }
    count.textContent = shown + " of " + items.length + " bookmarks";
  }
  q.addEventListener("input", filter); filter();
</script></body></html>
"""


def cmd_html(args, bookmarks):
    rows = []
    for b in bookmarks:
        url = b["url"]
        # Only http(s) links become clickable, so a bad entry can't run script code.
        href = html.escape(url, quote=True) if url.lower().startswith(("http://", "https://")) else "#"
        tags = "".join(f'<span class="tag">{html.escape(t)}</span>' for t in b.get("tags", []))
        rows.append(
            f'<li><a href="{href}" target="_blank" rel="noopener noreferrer">'
            f'{html.escape(b["title"])}</a><br>'
            f'<span class="url">{html.escape(url)}</span><br>'
            f'<span class="desc">{html.escape(b.get("description", ""))}</span><br>{tags}</li>'
        )
    out = Path(args.output)
    out.write_text(PAGE.replace("__ROWS__", "\n".join(rows)), encoding="utf-8")
    print(f"Wrote {len(bookmarks)} bookmarks to {out.resolve()}")
    if args.open:
        webbrowser.open(out.resolve().as_uri())
    return 0


# --------------------------------------------------------------------------
# ui: a local web app. Reads links.json; every change goes through `linkvault`
# --------------------------------------------------------------------------
UI_DIR = Path(__file__).resolve().parent / "ui"  # index.html, style.css, app.js live here
STATIC_FILES = {"/style.css": "text/css; charset=utf-8", "/app.js": "text/javascript; charset=utf-8"}


def find_linkvault(explicit):
    """Locate the Rust program: --bin, then PATH, then Cargo's install folder."""
    if explicit:
        return explicit if Path(explicit).exists() else None
    found = shutil.which("linkvault")
    if found:
        return found
    for name in ("linkvault.exe", "linkvault"):
        candidate = Path.home() / ".cargo" / "bin" / name
        if candidate.exists():
            return str(candidate)
    return None


def read_bookmarks_quiet(path: Path) -> list:
    """Like load_bookmarks, but an empty/missing file is just an empty list."""
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, list) else []


class UIHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):  # keep the console quiet
        pass

    @property
    def ctx(self):
        return self.server.ctx

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _host_ok(self) -> bool:
        # Blocks "DNS rebinding": other websites pointing a name at 127.0.0.1.
        return self.headers.get("Host", "").rsplit(":", 1)[0] in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"ok": False, "message": "bad host"})
        route = self.path.split("?", 1)[0]  # "/?add=..." is the bookmarklet
        if route in ("/", "/index.html") or route in STATIC_FILES:
            name = "index.html" if route in ("/", "/index.html") else route.lstrip("/")
            try:
                raw = (UI_DIR / name).read_bytes()
            except OSError:
                return self._send(500, {"ok": False, "message": f"Missing {UI_DIR / name}. Keep the ui folder next to vaultkit.py."})
            if name == "index.html":
                raw = raw.replace(b"__TOKEN__", self.ctx["token"].encode())
            return self._send(200, raw, "text/html; charset=utf-8" if name == "index.html" else STATIC_FILES[route])
        if route == "/api/shop":
            with self.ctx["lock"]:
                path = self.ctx["deals"]; store = shop.load_store(path)
                if shop.ensure_rates(store):  # at most twice a day; never fails the page
                    shop.save_store(path, store)
                return self._send(200, shop.view(store))
        if route == "/api/bookmarks":
            try:
                items = read_bookmarks_quiet(self.ctx["file"])
            except (json.JSONDecodeError, OSError) as err:
                return self._send(500, {"ok": False, "message": f"Cannot read bookmarks: {err}"})
            rows = [{**b, "number": i} for i, b in enumerate(items, start=1)]
            return self._send(200, {"bookmarks": rows, "can_write": bool(self.ctx["bin"])})
        self._send(404, {"ok": False, "message": "not found"})

    def _run(self, args):
        """Run the Rust program. Never through a shell, so input can't inject commands."""
        res = subprocess.run([self.ctx["bin"], *args], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=40)
        return res.returncode, (res.stdout + res.stderr).strip()

    def do_POST(self):
        if not self._host_ok():
            return self._send(403, {"ok": False, "message": "bad host"})
        if not hmac.compare_digest(self.headers.get("X-Token", ""), self.ctx["token"]):
            return self._send(403, {"ok": False, "message": "bad token, reload the page"})
        if not self.ctx["bin"] and not self.path.startswith("/api/shop/"):
            return self._send(503, {"ok": False, "message": "linkvault program not found"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 20_000:
                raise ValueError
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, json.JSONDecodeError):
            return self._send(400, {"ok": False, "message": "bad request"})

        if self.path == "/api/shop/peek":
            return self._peek(data)
        try:
            with self.ctx["lock"]:  # one change at a time
                if self.path.startswith("/api/shop/"):
                    return self._shop(data)
                if self.path == "/api/add":
                    return self._add(data)
                if self.path == "/api/remove":
                    return self._remove(data)
        except subprocess.TimeoutExpired:
            return self._send(504, {"ok": False, "message": "linkvault took too long"})
        self._send(404, {"ok": False, "message": "not found"})

    def _peek(self, data):
        try:
            out = shop.peek_view(shop.load_store(self.ctx["deals"]), str(data.get("url", "")))
        except ValueError as err:
            return self._send(400, {"ok": False, "message": str(err)})
        self._send(200, {"ok": True, **out})

    def _shop(self, data):
        path = self.ctx["deals"]; store = shop.load_store(path); op = self.path.rsplit("/", 1)[1]
        text = lambda key, default="": str(data.get(key, default))
        try:
            if op == "search":
                return self._send(200, {"ok": True, "results": shop.search(text("query"), text("kind", "product"), store["country"])})
            if op == "add": shop.add_item(store, text("url"), text("kind", "product"), data.get("min"), data.get("max"))
            elif op == "bookmark": shop.bookmark(store, text("url"), text("title"), text("kind", "product"), text("query"))
            elif op == "refresh": shop.refresh(store, data.get("id"))
            elif op == "remove": shop.remove(store, text("id"))
            elif op == "locate": shop.locate(store)
            elif op == "settings": shop.set_settings(store, text("country"), text("currency"))
            else: return self._send(404, {"ok": False, "message": "not found"})
            shop.ensure_rates(store)
        except ValueError as err:
            return self._send(400, {"ok": False, "message": str(err)})
        except OSError as err:
            return self._send(502, {"ok": False, "message": f"Network problem: {err}"})
        shop.save_store(path, store)
        self._send(200, {"ok": True, **shop.view(store)})

    def _add(self, data):
        url = str(data.get("url", "")).strip()
        if not url.lower().startswith(("http://", "https://")):
            return self._send(400, {"ok": False, "message": "URL must start with http:// or https://"})
        args = ["add", url]
        title = str(data.get("title", "")).strip()
        if title:
            args.append("--title=" + title)  # "=" form: a title like "-x" is never read as a flag
        tags = [str(t).strip() for t in data.get("tags", []) if str(t).strip()]
        if tags:
            args.append("--tags=" + ",".join(tags))
        code, message = self._run(args)
        self._send(200, {"ok": code == 0, "duplicate": code == 2, "message": message})

    def _remove(self, data):
        try:
            number, url = int(data.get("number")), str(data.get("url", ""))
            items = read_bookmarks_quiet(self.ctx["file"])
        except (TypeError, ValueError, json.JSONDecodeError):
            return self._send(400, {"ok": False, "message": "bad request"})
        # Numbers shift after every delete, so confirm the page isn't out of date.
        if not 1 <= number <= len(items) or items[number - 1].get("url") != url:
            return self._send(409, {"ok": False, "message": "The list changed. It has been reloaded; try again."})
        code, message = self._run(["remove", str(number)])
        self._send(200, {"ok": code == 0, "message": message})


def cmd_ui(args, _bookmarks):
    exe = find_linkvault(args.bin)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), UIHandler)  # this computer only
    except OSError as err:
        sys.exit(f"Could not start on port {args.port}: {err}\nTry another: python vaultkit.py ui --port 8800")
    server.ctx = {"token": secrets.token_urlsafe(24), "file": args.file or data_file(),
                  "bin": exe, "lock": threading.Lock(),
                  "deals": Path(args.file or data_file()).parent / "deals.json"}
    url = f"http://127.0.0.1:{args.port}/"
    print(f"linkvault UI running at {url}")
    print("Using program:", exe or "NOT FOUND (page will be read-only)")
    print("Press Ctrl+C to stop.")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(prog="vaultkit", description="Companion tools for linkvault.")
    parser.add_argument("--file", type=Path, default=None,
                        help="path to links.json (default: the same file linkvault uses)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("check", help="find dead links (parallel, fast)")
    p.add_argument("--workers", type=int, default=8, help="simultaneous checks (default 8)")
    p.add_argument("--timeout", type=float, default=8, help="seconds per site (default 8)")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("csv", help="export bookmarks to a CSV file")
    p.add_argument("-o", "--output", default="bookmarks.csv")
    p.set_defaults(func=cmd_csv)

    p = sub.add_parser("html", help="build a searchable HTML page")
    p.add_argument("-o", "--output", default="bookmarks.html")
    p.add_argument("--open", action="store_true", help="open the page in your browser")
    p.set_defaults(func=cmd_html)

    p = sub.add_parser("ui", help="open a local web app (search, add, delete)")
    p.add_argument("--port", type=int, default=8765, help="port to use (default 8765)")
    p.add_argument("--bin", default=None, help="full path to linkvault.exe if it is not on your PATH")
    p.add_argument("--no-browser", action="store_true", help="don't open the browser automatically")
    p.set_defaults(func=cmd_ui)

    args = parser.parse_args()
    if args.command == "ui":
        return cmd_ui(args, None)  # the web app reads the file itself, on every request
    bookmarks = load_bookmarks(args.file or data_file())
    return args.func(args, bookmarks)


if __name__ == "__main__":
    sys.exit(main())