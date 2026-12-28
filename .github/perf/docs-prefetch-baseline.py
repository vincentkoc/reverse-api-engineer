"""Profile an unmodified production docs export in a loopback-only browser."""
import gzip
import json
import re
import shutil
import statistics
import time
from functools import lru_cache, partial
from html import unescape
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


OUT = Path("out").resolve()
READ_MS = 5000
HOVER_MS = 250
TRIALS = 4
LOCALES = {"en": "/docs", "fr": "/docs/fr", "zh": "/docs/zh"}
VIEWS = {"desktop": (1440, 900), "mobile": (390, 844)}
NETWORK = dict(offline=False, latency=80, downloadThroughput=200_000,
               uploadThroughput=75_000, connectionType="cellular3g")
GZIP_TYPES = {".html", ".css", ".js", ".txt", ".rsc", ".json"}


@lru_cache(maxsize=300)
def encoded(path):
    return gzip.compress(path.read_bytes(), compresslevel=6, mtime=0)


class LocalStatic(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_CONNECT(self):
        self.send_error(403)

    def do_GET(self):
        if not self.path.startswith("/") or self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
            self.send_error(403)
            return
        path = Path(self.translate_path(self.path))
        if path.is_dir() and urlsplit(self.path).path.endswith("/"):
            path = path / "index.html"
        if path.is_file() and path.suffix in GZIP_TYPES and "gzip" in self.headers.get("Accept-Encoding", ""):
            body = encoded(path)
            self.send_response(200)
            self.send_header("Content-Type", self.guess_type(str(path)))
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()


class Traffic:
    def __init__(self, context, page, origin, route_assets):
        self.requests = {}
        self.route_assets = route_assets
        self.client = context.new_cdp_session(page)
        self.client.send("Network.enable")
        self.client.send("Network.emulateNetworkConditions", NETWORK)

        def requested(event):
            request = event["request"]
            parts = urlsplit(request["url"])
            if f"{parts.scheme}://{parts.netloc}" == origin:
                self.requests[event["requestId"]] = {"path": parts.path, "status": None, "bytes": 0,
                                                     "finished": False, "failed": False, "canceled": False}

        def received(event):
            record = self.requests.get(event["requestId"])
            if record is not None:
                record["status"] = event["response"]["status"]

        def finished(event):
            record = self.requests.get(event["requestId"])
            if record is not None:
                record["bytes"] = round(event["encodedDataLength"])
                record["finished"] = True

        def failed(event):
            record = self.requests.get(event["requestId"])
            if record is not None:
                record["failed"] = True
                record["canceled"] = bool(event.get("canceled"))

        self.client.on("Network.requestWillBeSent", requested)
        self.client.on("Network.responseReceived", received)
        self.client.on("Network.loadingFinished", finished)
        self.client.on("Network.loadingFailed", failed)

    def snapshot(self, entry, sidebar_only, chosen=None):
        records = list(self.requests.values())
        successful = [request for request in records
                      if request["finished"] and request["status"] is not None and request["status"] < 400]
        route_records = [(self.route_assets.get(request["path"]), request) for request in successful]
        other_route = [(route, request) for route, request in route_records if route and route != entry]
        unused_sidebar = [(route, request) for route, request in other_route
                          if route in sidebar_only and route != chosen]
        return {
            "encoded_bytes": sum(request["bytes"] for request in successful),
            "off_route_bytes": sum(request["bytes"] for _, request in other_route),
            "off_route_requests": len(other_route),
            "unused_sidebar_bytes": sum(request["bytes"] for _, request in unused_sidebar),
            "unused_sidebar_routes": len({route for route, _ in unused_sidebar}),
            "unused_sidebar_requests": len(unused_sidebar),
            "http_errors": sum(request["status"] is not None and request["status"] >= 400 for request in records),
            "failed": sum(request["failed"] and not request["canceled"] for request in records),
            "canceled": sum(request["canceled"] for request in records),
            "pending": sum(not request["failed"] and not request["finished"] for request in records),
        }


def visible_routes(page):
    return page.evaluate(r"""() => {
      const sidebar = new Set();
      const other = new Set();
      for (const link of document.querySelectorAll('a[href^="/docs"]')) {
        const rect = link.getBoundingClientRect();
        if (!rect.width || !rect.height || rect.bottom < 0 || rect.top > innerHeight ||
            rect.right < 0 || rect.left > innerWidth || getComputedStyle(link).visibility !== "visible") continue;
        const visible = document.elementFromPoint(
          Math.max(0, Math.min(innerWidth - 1, rect.left + rect.width / 2)),
          Math.max(0, Math.min(innerHeight - 1, rect.top + rect.height / 2)),
        );
        if (!visible || !link.contains(visible)) continue;
        const route = new URL(link.href).pathname.replace(/\/$/, "");
        (link.closest("nav[lang]") ? sidebar : other).add(route);
      }
      return { sidebar: [...sidebar], other: [...other] };
    }""")


def heading_for(out, route):
    source = out.joinpath(route.lstrip("/"), "index.html").read_text()
    match = re.search(r"<h1(?:\s[^>]*)?>(.*?)</h1>", source, re.DOTALL)
    if match is None:
        raise RuntimeError("Pinned target route did not emit a heading")
    return unescape(re.sub(r"<[^>]+>", "", match[1]))


def title_for(out, route):
    source = out.joinpath(route.lstrip("/"), "index.html").read_text()
    match = re.search(r"<title>(.*?)</title>", source, re.DOTALL)
    if match is None:
        raise RuntimeError("Pinned target route did not emit a title")
    return unescape(match[1])


def docs_state(page):
    return page.evaluate("""() => ({
      title: document.title,
      article: document.querySelector("main article").innerText,
      language: document.querySelector("main article").lang,
      metadata: Array.from(document.head.querySelectorAll(
        'meta[name="description"], link[rel=canonical], link[rel=alternate]'
      ), el => Array.from(el.attributes, a => [a.name, a.value])),
      sidebar: Array.from(document.querySelectorAll("nav[lang] a"),
        a => [a.getAttribute("href"), a.textContent, a.className]),
    })""")


def profile(browser, origin, route_assets, locale, view, out=OUT, interaction=None, parity=False):
    width, height = VIEWS[view]
    mobile = view == "mobile"
    interaction = interaction or ("tap" if mobile else "hover")
    entry = LOCALES[locale]
    context = browser.new_context(
        viewport={"width": width, "height": height},
        is_mobile=mobile, has_touch=mobile, service_workers="block",
    )
    try:
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda error: page_errors.append(type(error).__name__))
        traffic = Traffic(context, page, origin, route_assets)
        page.goto(f"{origin}{entry}/", wait_until="load")
        expect(page.locator("main article h1")).to_have_text(heading_for(out, entry))
        page.wait_for_timeout(READ_MS)
        loaded = visible_routes(page)
        idle_only = set(loaded["sidebar"]) - set(loaded["other"])
        idle = traffic.snapshot(entry, idle_only)

        if mobile:
            page.locator("details").filter(has=page.locator("nav[lang]")).locator("summary").tap()
            page.wait_for_timeout(READ_MS)
        visible = visible_routes(page)
        only_sidebar = set(visible["sidebar"]) - set(visible["other"])
        chosen = next(route for route in visible["sidebar"] if route != entry)
        heading = heading_for(out, chosen)
        title = title_for(out, chosen) if parity else None
        before = traffic.snapshot(entry, only_sidebar, chosen)
        before_state = docs_state(page) if parity else None
        page.evaluate("window.__sidebarNavigation = true")
        link = page.locator(f'nav[lang] a[href="{chosen}/"], nav[lang] a[href="{chosen}"]').filter(visible=True).first
        if interaction == "hover":
            link.hover()
            page.wait_for_timeout(HOVER_MS)
        elif interaction == "keyboard":
            for _ in range(80):
                page.keyboard.press("Tab")
                if link.evaluate("(link) => document.activeElement === link"):
                    break
            else:
                raise RuntimeError("Sidebar link could not receive focus with Tab")
            page.wait_for_timeout(HOVER_MS)
        start = time.monotonic()
        if interaction == "tap":
            link.tap()
        elif interaction == "keyboard":
            page.keyboard.press("Enter")
        elif interaction == "modifier":
            with context.expect_page() as opened:
                link.click(modifiers=["Control"])
            target = opened.value
            target.wait_for_url(lambda url: urlsplit(url).path.rstrip("/") == chosen)
            expect(target.locator("main article h1")).to_have_text(heading)
            if parity:
                expect(target).to_have_title(title)
            if urlsplit(page.url).path.rstrip("/") != entry:
                raise RuntimeError("Modifier click changed the original document")
            return {"locale": locale, "view": view, "interaction": interaction,
                    "parity": [before_state, docs_state(target)] if parity else None}
        else:
            link.click()
        page.wait_for_url(lambda url: urlsplit(url).path.rstrip("/") == chosen)
        expect(page.locator("main article h1")).to_have_text(heading)
        duration_ms = (time.monotonic() - start) * 1000
        if parity:
            expect(page).to_have_title(title)
        if not page.evaluate("window.__sidebarNavigation === true"):
            raise RuntimeError("Sidebar link reloaded the document instead of using SPA navigation")
        after = traffic.snapshot(entry, only_sidebar, chosen)
        return {"locale": locale, "view": view, "visible_idle_links": len(loaded["sidebar"]),
                "visible_menu_links": len(visible["sidebar"]), "idle": idle,
                "before_click": before, "after_click": after, "click_ms": round(duration_ms, 2),
                "page_errors": len(page_errors), "interaction": interaction,
                "parity": [before_state, docs_state(page)] if parity else None}
    finally:
        context.close()


def summary(rows):
    values = {}
    for name, data in {
        "idle_encoded_bytes": [row["idle"]["encoded_bytes"] for row in rows],
        "idle_off_route_bytes": [row["idle"]["off_route_bytes"] for row in rows],
        "idle_unused_sidebar_bytes": [row["idle"]["unused_sidebar_bytes"] for row in rows],
        "before_click_unused_sidebar_bytes": [row["before_click"]["unused_sidebar_bytes"] for row in rows],
        "before_click_unused_sidebar_requests": [row["before_click"]["unused_sidebar_requests"] for row in rows],
        "click_ms": [row["click_ms"] for row in rows],
    }.items():
        values[name] = {"median": statistics.median(data), "range": [min(data), max(data)]}
    return values


def main():
    chrome = shutil.which("google-chrome")
    if chrome is None:
        raise RuntimeError("Expected the runner's Chrome binary")
    doc_files = sorted((OUT / "docs").rglob("index.html"))
    if len(doc_files) != 60:
        raise RuntimeError(f"Expected 60 production docs pages, got {len(doc_files)}")
    route_assets = {"/" + file.relative_to(OUT).as_posix():
                    "/" + file.parent.relative_to(OUT).as_posix()
                    for file in (OUT / "docs").rglob("*.txt")}
    if not route_assets:
        raise RuntimeError("Static export has no compiled Next Flight payloads")
    print(json.dumps({"read_ms": READ_MS, "hover_ms": HOVER_MS, "trials_per_case": TRIALS,
                      "viewports": VIEWS, "network": NETWORK, "docs_pages": len(doc_files),
                      "flight_files": len(route_assets)}), flush=True)

    handler = partial(LocalStatic, directory=str(OUT))
    rows = []
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        server.daemon_threads = True
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        origin = f"http://127.0.0.1:{server.server_port}"
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(
                    executable_path=chrome,
                    args=[f"--proxy-server={origin}", "--proxy-bypass-list=127.0.0.1",
                          "--disable-background-networking",
                          "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"],
                )
                cases = [(locale, view) for locale in LOCALES for view in VIEWS]
                for trial in range(TRIALS):
                    for locale, view in (cases if trial % 2 == 0 else reversed(cases)):
                        result = profile(browser, origin, route_assets, locale, view)
                        rows.append(result)
                        print("TRIAL " + json.dumps({"trial": trial + 1, **result}), flush=True)
                browser.close()
        finally:
            server.shutdown()
            thread.join()
    for locale in LOCALES:
        for view in VIEWS:
            matched = [row for row in rows if row["locale"] == locale and row["view"] == view]
            print("PROFILE " + json.dumps({"locale": locale, "view": view, "count": len(matched),
                                           **summary(matched)}), flush=True)
    errors = sum(row["after_click"]["http_errors"] + row["after_click"]["failed"] +
                 row["page_errors"] for row in rows)
    print(f"Loopback cases: {len(rows)}, HTTP/network and JavaScript errors: {errors}", flush=True)
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
