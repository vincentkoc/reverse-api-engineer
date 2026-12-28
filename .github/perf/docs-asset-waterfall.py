"""Measure static docs transfer and coverage on an isolated loopback server."""
import gzip
import heapq
import json
import re
import shutil
from collections import defaultdict
from functools import lru_cache, partial
from html import unescape
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


OUT = Path("out").resolve()
FORMATS = {".html", ".css", ".js", ".txt", ".rsc", ".json", ".svg"}
CASES = [
    ("/docs/", "desktop"),
    ("/docs/", "mobile"),
    ("/docs/fr/", "desktop"),
    ("/docs/zh/", "desktop"),
]
VIEWPORTS = {"desktop": {"width": 1440, "height": 900},
             "mobile": {"width": 390, "height": 844}}


@lru_cache(maxsize=200)
def compress(path):
    return gzip.compress(path.read_bytes(), compresslevel=6, mtime=0)


class StaticHandler(SimpleHTTPRequestHandler):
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
            path /= "index.html"
        if path.is_file() and path.suffix in FORMATS and "gzip" in self.headers.get("Accept-Encoding", ""):
            body = compress(path)
            self.send_response(200)
            self.send_header("Content-Type", self.guess_type(str(path)))
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()


def union(spans):
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def width(spans):
    return sum(end - start for start, end in union(spans))


def used_js_ranges(functions):
    # A nested zero-count block overrides its executing ancestor.
    ranges = [part for function in functions for part in function["ranges"]]
    events = defaultdict(list)
    for part in ranges:
        start, end, count = (part[k] for k in ("startOffset", "endOffset", "count"))
        if end > start:
            events[start].append((end - start, count, end))
            events.setdefault(end, [])
    active = []
    used = []
    points = sorted(events)
    for point, following in zip(points, points[1:]):
        for entry in events[point]:
            heapq.heappush(active, entry)
        while active and active[0][2] <= point:
            heapq.heappop(active)
        if active and active[0][1]:
            used.append((point, following))
    return (points[-1] if points else 0), used


class Profile:
    def __init__(self, page, context, origin):
        self.origin = origin
        self.requests = {}
        self.sheets = {}
        self.client = context.new_cdp_session(page)
        for domain in ("Network", "DOM", "CSS", "Profiler"):
            self.client.send(f"{domain}.enable")
        self.client.send("Network.emulateNetworkConditions", {
            "offline": False, "latency": 80, "downloadThroughput": 200_000,
            "uploadThroughput": 75_000, "connectionType": "cellular3g",
        })
        self.client.on("Network.requestWillBeSent", self.request)
        self.client.on("Network.responseReceived", self.response)
        self.client.on("Network.loadingFinished", self.finished)
        self.client.on("Network.loadingFailed", self.failed)
        self.client.on("CSS.styleSheetAdded", self.stylesheet)
        self.client.send("Profiler.startPreciseCoverage", {"callCount": True, "detailed": True})
        self.client.send("CSS.startRuleUsageTracking")

    def local_path(self, url):
        parts = urlsplit(url)
        if f"{parts.scheme}://{parts.netloc}" == self.origin:
            return parts.path
        return None

    def request(self, event):
        path = self.local_path(event["request"]["url"])
        if path:
            self.requests[event["requestId"]] = {
                "path": path, "type": event.get("type", "Other"), "status": None,
                "bytes": 0, "done": False, "failed": False, "canceled": False,
            }

    def response(self, event):
        request = self.requests.get(event["requestId"])
        if request is not None:
            request["type"] = event.get("type", request["type"])
            request["status"] = event["response"]["status"]

    def finished(self, event):
        request = self.requests.get(event["requestId"])
        if request is not None:
            request["bytes"] = round(event["encodedDataLength"])
            request["done"] = True

    def failed(self, event):
        request = self.requests.get(event["requestId"])
        if request is not None:
            request["failed"] = True
            request["canceled"] = bool(event.get("canceled"))

    def stylesheet(self, event):
        header = event["header"]
        path = self.local_path(header.get("sourceURL", ""))
        if path and path.endswith(".css"):
            self.sheets[header["styleSheetId"]] = (path, header.get("length", 0))

    def transfer(self):
        categories = defaultdict(lambda: [0, 0])
        assets = defaultdict(lambda: [0, 0])
        errors = canceled = pending = 0
        for request in self.requests.values():
            path = request["path"]
            kind = request["type"]
            if path.startswith("/docs") and path.endswith((".txt", ".rsc")):
                kind = "Docs Flight"
            if request["done"]:
                categories[kind][0] += request["bytes"]
                categories[kind][1] += 1
                assets[(kind, path)][0] += request["bytes"]
                assets[(kind, path)][1] += 1
            errors += (request["status"] is not None and request["status"] >= 400)
            errors += request["failed"] and not request["canceled"]
            canceled += request["canceled"]
            pending += not request["done"] and not request["failed"]
        return {"categories": dict(categories),
                "assets": [[kind, path, *size] for (kind, path), size in
                           sorted(assets.items(), key=lambda item: (-item[1][0], item[0]))],
                "errors": errors, "canceled": canceled, "pending": pending}

    def js(self):
        result = {}
        for script in self.client.send("Profiler.takePreciseCoverage")["result"]:
            path = self.local_path(script["url"])
            if path and path.endswith(".js"):
                result[script["scriptId"]] = (path, *used_js_ranges(script["functions"]))
        return result

    def css(self, method, field):
        return self.client.send(f"CSS.{method}")[field]


def js_summary(initial, after):
    by_path = defaultdict(lambda: [0, [], []])
    for script_id in initial.keys() | after.keys():
        first = initial.get(script_id, ("", 0, []))
        second = after.get(script_id, ("", 0, []))
        path = first[0] or second[0]
        data = by_path[path]
        data[0] = max(data[0], first[1], second[1])
        data[1].extend(first[2])
        data[2].extend(first[2] + second[2])
    return [[path, total, width(before), width(through)] for path, (total, before, through)
            in sorted(by_path.items())]


def css_summary(sheets, initial, after):
    by_path = defaultdict(lambda: [0, [], []])
    for phase, rules in enumerate((initial, initial + after), 1):
        for rule in rules:
            key = rule["styleSheetId"]
            if key in sheets:
                path, length = sheets[key]
                data = by_path[path]
                data[0] = max(data[0], length, rule["endOffset"])
                if rule["used"]:
                    data[phase].append((rule["startOffset"], rule["endOffset"]))
    return [[path, total, width(before), width(through)] for path, (total, before, through)
            in sorted(by_path.items())]


def exercise(page, origin, entry, mobile):
    page.get_by_role("button", name="Switch to dark mode").click()
    expect(page.get_by_role("button", name="Switch to light mode")).to_be_visible()
    if mobile:
        page.locator("details").filter(has=page.locator("nav[lang]")).locator("summary").tap()
    sidebar = page.locator("nav[lang]").filter(visible=True)
    folder = sidebar.locator("button").first
    if folder.count():
        folder.click()
        folder.click()
    links = sidebar.locator("a").filter(visible=True)
    paths = links.evaluate_all("links => links.map(link => link.getAttribute('href'))")
    index = next(i for i, path in enumerate(paths) if path.startswith("/docs") and
                 path.rstrip("/") != entry.rstrip("/"))
    target = urlsplit(paths[index]).path.rstrip("/")
    page.evaluate("window.__waterfallNavigation = true")
    links.nth(index).click()
    page.wait_for_url(lambda url: urlsplit(url).path.rstrip("/") == target)
    rendered = OUT.joinpath(target.lstrip("/"), "index.html").read_text()
    heading = re.search(r"<h1(?:\s[^>]*)?>(.*?)</h1>", rendered, re.DOTALL)
    if not heading:
        raise RuntimeError("Destination static HTML omitted its heading")
    expect(page.locator("main article h1")).to_have_text(unescape(re.sub("<[^>]+>", "", heading[1])))
    if not page.evaluate("window.__waterfallNavigation === true"):
        raise RuntimeError("Docs navigation caused a full reload")
    return target


def run_case(browser, origin, route, view):
    mobile = view == "mobile"
    context = browser.new_context(viewport=VIEWPORTS[view], is_mobile=mobile, has_touch=mobile,
                                  service_workers="block", color_scheme="light")
    try:
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda error: page_errors.append(type(error).__name__))
        profile = Profile(page, context, origin)
        page.goto(f"{origin}{route}", wait_until="load")
        expect(page.locator("main article h1")).to_be_visible()
        page.wait_for_timeout(5000)
        initial = profile.transfer()
        js_initial = profile.js()
        css_initial = profile.css("takeCoverageDelta", "coverage")
        fonts = page.evaluate("""() => ({
          preload: Array.from(document.querySelectorAll('link[rel="preload"][as="font"]'),
                link => new URL(link.href).pathname),
          loaded: Array.from(document.fonts, font => [font.family, font.style, font.status]),
        })""")
        target = exercise(page, origin, route, mobile)
        page.wait_for_timeout(1000)
        complete = profile.transfer()
        js_after = profile.js()
        css_after = profile.css("stopRuleUsageTracking", "ruleUsage")
        profile.client.send("Profiler.stopPreciseCoverage")
        return {"route": route, "viewport": view, "destination": target,
                "initial": initial, "through_interaction": complete,
                "fonts": fonts, "js_units": js_summary(js_initial, js_after),
                "css_units": css_summary(profile.sheets, css_initial, css_after),
                "page_errors": len(page_errors)}
    finally:
        context.close()


def main():
    chrome = shutil.which("google-chrome")
    if not chrome or len(list((OUT / "docs").rglob("index.html"))) != 60:
        raise RuntimeError("Expected the pinned Chrome runtime and 60 exported docs pages")
    handler = partial(StaticHandler, directory=str(OUT))
    errors = 0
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
                for route, view in CASES:
                    result = run_case(browser, origin, route, view)
                    errors += result["through_interaction"]["errors"] + result["page_errors"]
                    print("WATERFALL " + json.dumps(result, separators=(",", ":")), flush=True)
                browser.close()
        finally:
            server.shutdown()
            thread.join()
    print(f"Website cases {len(CASES)}. HTTP/network/JavaScript errors {errors}.", flush=True)
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
