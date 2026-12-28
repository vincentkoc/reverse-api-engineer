"""Paired static docs transfer/hero paint proof on loopback only."""
import base64
import hashlib
import json
import math
import re
import runpy
import shutil
import statistics
import sys
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


SOURCE = "/illustrations/hero-isoB-0.webp"
HEROES = {SOURCE, *(f"/illustrations/hero-isoB-0-{w}.webp" for w in (546, 1092))}
GROUPS = [
    ("desktop-1x", 1440, 900, 1, False, 546, 4),
    ("desktop-2x", 1440, 900, 2, False, 1092, 2),
    ("mobile-1x", 390, 844, 1, True, 546, 2),
    ("mobile-2x", 390, 844, 2, True, 1092, 4),
    ("mobile-fallback-4x", 430, 932, 4, True, 2912, 2),
]
ORIGINAL = "59afe4fb9940a580cff8195e093f8add1d28de027986efc430baa2880ee255f4"
STATIC = runpy.run_path(str(Path(__file__).with_name("docs-asset-waterfall.py")))["StaticHandler"]

OBSERVERS = """(() => {
  window.__heroTiming = {hero: [], lcp: []};
  new PerformanceObserver(list => {
    for (const entry of list.getEntries()) {
      if (entry.identifier === 'responsive-hero' && entry.renderTime) {
        window.__heroTiming.hero.push(entry.renderTime);
      }
    }
  }).observe({type: 'element', buffered: true});
  new PerformanceObserver(list => {
    for (const entry of list.getEntries()) {
      window.__heroTiming.lcp.push(entry.startTime);
    }
  }).observe({type: 'largest-contentful-paint', buffered: true});
  const observeHero = () => {
    for (const img of document.querySelectorAll('img.hero-art:not([elementtiming])')) {
      img.setAttribute('elementtiming', 'responsive-hero');
    }
  };
  new MutationObserver(observeHero).observe(document, {childList: true, subtree: true});
  observeHero();
})()"""

PIXELS = """img => {
  const ratio = devicePixelRatio;
  const canvas = document.createElement('canvas');
  canvas.width = Math.round(img.clientWidth * ratio);
  canvas.height = Math.round(img.clientHeight * ratio);
  const ctx = canvas.getContext('2d');
  ctx.imageSmoothingQuality = 'high';
  if (getComputedStyle(img).objectFit === 'cover') {
    const scale = Math.max(canvas.width / img.naturalWidth, canvas.height / img.naturalHeight);
    const width = img.naturalWidth * scale;
    const height = img.naturalHeight * scale;
    ctx.drawImage(img, (canvas.width - width) / 2, (canvas.height - height) / 2, width, height);
  } else {
    ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
  }
  const rgba = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
  let bytes = '';
  for (let offset = 0; offset < rgba.length; offset += 16384) {
    bytes += String.fromCharCode(...rgba.subarray(offset, offset + 16384));
  }
  return [canvas.width, canvas.height, btoa(bytes)];
}"""


class RangeStatic(STATIC):
    def do_GET(self):
        path = urlsplit(self.path).path
        match = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        trusted = self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"
        if trusted and path.startswith("/") and path.endswith(".mp4") and match:
            source = Path(self.translate_path(self.path))
            if source.is_file():
                size = source.stat().st_size
                start = int(match[1])
                end = min(size - 1, int(match[2])) if match[2] else size - 1
                if start <= end:
                    self.send_response(206)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.send_header("Content-Length", str(end - start + 1))
                    self.end_headers()
                    try:
                        with source.open("rb") as data:
                            data.seek(start)
                            for _ in range((end - start) // 65536 + 1):
                                count = min(65536, end - data.tell() + 1)
                                self.wfile.write(data.read(count))
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    return
        super().do_GET()


class Network:
    def __init__(self, context, page, origin):
        self.origin = origin
        self.records = {}
        cdp = context.new_cdp_session(page)
        cdp.send("Network.enable")
        cdp.send("Network.emulateNetworkConditions", {
            "offline": False, "latency": 80, "downloadThroughput": 200_000,
            "uploadThroughput": 75_000, "connectionType": "cellular3g",
        })
        cdp.on("Network.requestWillBeSent", self.request)
        cdp.on("Network.responseReceived", self.response)
        cdp.on("Network.loadingFinished", self.finish)
        cdp.on("Network.loadingFailed", self.fail)

    def request(self, event):
        url = urlsplit(event["request"]["url"])
        if self.origin == f"{url.scheme}://{url.netloc}":
            self.records[event["requestId"]] = {
                "path": url.path, "bytes": 0, "status": None, "failed": False, "canceled": False,
            }

    def response(self, event):
        record = self.records.get(event["requestId"])
        if record is not None:
            record["status"] = event["response"]["status"]

    def finish(self, event):
        record = self.records.get(event["requestId"])
        if record is not None:
            record["bytes"] = round(event["encodedDataLength"])

    def fail(self, event):
        record = self.records.get(event["requestId"])
        if record is not None:
            record["failed"] = True
            record["canceled"] = bool(event.get("canceled"))

    def snapshot(self):
        total = 0
        hero = defaultdict(int)
        errors = canceled = 0
        for record in self.records.values():
            total += record["bytes"]
            if record["path"] in HEROES:
                hero[record["path"]] += record["bytes"]
            errors += record["status"] is not None and record["status"] >= 400
            errors += record["failed"] and not record["canceled"]
            canceled += record["canceled"]
        return {"total": total, "hero": dict(hero), "errors": errors, "canceled": canceled}


@contextmanager
def serve(out):
    handler = partial(RangeStatic, directory=str(out))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        server.daemon_threads = True
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def require_hero(transfer, expected):
    if set(transfer["hero"]) != {expected} or not transfer["hero"][expected]:
        raise RuntimeError(f"Expected one selected hero transfer {expected}; got {transfer['hero']}")


def browser_case(browser, origin, mode, stage, expected, sample_pixels):
    _, width, height, scale, mobile, _, _ = mode
    context = browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=scale,
                                  is_mobile=mobile, has_touch=mobile, reduced_motion="reduce",
                                  service_workers="block", color_scheme="light")
    try:
        page = context.new_page()
        page.add_init_script(OBSERVERS)
        page_errors = []
        page.on("pageerror", lambda error: page_errors.append(type(error).__name__))
        net = Network(context, page, origin)
        before_click = None
        if stage == "spa":
            page.goto(f"{origin}/docs/", wait_until="load")
            expect(page.locator("main article h1")).to_be_visible()
            page.wait_for_timeout(5000)
            before_click = net.snapshot()
            require_hero(before_click, expected)
            page.evaluate("window.__docsSentinel = true")
            start = page.evaluate("performance.now()")
            page.locator('header a[href="/"]').click()
            page.wait_for_url(f"{origin}/")
            if not page.evaluate("window.__docsSentinel === true"):
                raise RuntimeError("Docs logo lost its client navigation")
        else:
            start = 0
            page.goto(f"{origin}/", wait_until="domcontentloaded")
        image = page.locator("img.hero-art")
        expect(image).to_be_visible()
        image.evaluate("img => img.decode()")
        decoded = page.evaluate("performance.now()")
        page.wait_for_function("start => window.__heroTiming.hero.some(time => time >= start)", arg=start)
        if stage == "direct":
            page.wait_for_function("window.__heroTiming.lcp.length > 0")
            page.wait_for_timeout(300)
        info = image.evaluate("""img => {
          const style = getComputedStyle(img);
          return {path: new URL(img.currentSrc).pathname, width: img.clientWidth,
                  height: img.clientHeight, fit: style.objectFit, position: style.objectPosition,
                  name: img.alt, heading: document.querySelector('main h1, h1').textContent};
        }""")
        if info["path"] != expected:
            raise RuntimeError(f"Home displayed {info['path']} instead of {expected}")
        timings = page.evaluate("window.__heroTiming")
        elapsed = min(value for value in timings["hero"] if value >= start) - start
        transfer = net.snapshot()
        require_hero(transfer, expected)
        if transfer["errors"] or page_errors:
            raise RuntimeError("Unexpected loopback HTTP/network/JavaScript error")
        row = {"hero_paint_ms": round(elapsed, 2), "hero_decoded_ms": round(decoded - start, 2),
               "lcp_ms": timings["lcp"][-1] if stage == "direct" else None,
               "docs_before_click": before_click, "through_home": transfer,
               "page_errors": len(page_errors), **info}
        return row, (image.evaluate(PIXELS) if sample_pixels else None)
    finally:
        context.close()


def compare_static(baseline, candidate):
    docs = {path.relative_to(baseline) for path in (baseline / "docs").rglob("index.html")}
    if len(docs) != 60 or docs != {path.relative_to(candidate) for path in (candidate / "docs").rglob("index.html")}:
        raise RuntimeError("Expected matching 60 docs routes")
    for path in docs:
        def visible(out):
            html = (out / path).read_text()
            return [re.search(pattern, html, re.DOTALL)[0]
                    for pattern in (r"<title>.*?</title>", r"<main\b.*?</main>")]
        if visible(baseline) != visible(candidate):
            raise RuntimeError("Docs changed during the hero-only patch")
    if (baseline / "llms.txt").read_bytes() != (candidate / "llms.txt").read_bytes():
        raise RuntimeError("Docs index changed")
    for variant in (baseline, candidate):
        if hashlib.sha256((variant / SOURCE.lstrip("/")).read_bytes()).hexdigest() != ORIGINAL:
            raise RuntimeError("Original hero asset changed")
        hints = []
        for path in variant.glob("__next.*.txt"):
            for line in path.read_text().splitlines():
                if "/illustrations/hero-isoB-0" in line and ":HL" in line:
                    hints.append(path.name)
        print("HOME-FLIGHT " + json.dumps({"variant": variant.name, "image_hint_files": sorted(set(hints))}), flush=True)
    print("Verified matching 60 docs responses and unchanged original image bytes", flush=True)


def compare_pixels(first, second):
    if first[:2] != second[:2]:
        raise RuntimeError("Rendered hero pixel geometry changed")
    left, right = (base64.b64decode(item[2], validate=True) for item in (first, second))
    mse = sum((a - b) ** 2 for a, b in zip(left, right, strict=True)) / len(left)
    psnr = None if mse == 0 else 10 * math.log10(255 ** 2 / mse)
    if psnr is not None and psnr < 40:
        raise RuntimeError(f"Rendered hero appearance failed its 40 dB bound: {psnr:.2f}")
    return {"dimensions": first[:2], "exact": psnr is None,
            "psnr_db": None if psnr is None else round(psnr, 2)}


def metrics(values):
    return {"median": statistics.median(values), "range": [min(values), max(values)]}


def main():
    baseline, candidate = [Path(path).resolve() for path in sys.argv[1:]]
    compare_static(baseline, candidate)
    chrome = shutil.which("google-chrome")
    if not chrome:
        raise RuntimeError("Expected hosted Chrome")
    with ExitStack() as stack:
        origins = {mode: stack.enter_context(serve(path)) for mode, path in
                   (("baseline", baseline), ("candidate", candidate))}
        p = stack.enter_context(sync_playwright())
        browser = p.chromium.launch(executable_path=chrome, args=[
            f"--proxy-server={origins['baseline']}", "--proxy-bypass-list=127.0.0.1",
            "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
        ])
        stack.callback(browser.close)
        for mode in GROUPS:
            name, _, _, _, _, selection, count = mode
            expected = SOURCE if selection == 2912 else f"/illustrations/hero-isoB-0-{selection}.webp"
            for stage in ("direct", "spa"):
                rows = {"baseline": [], "candidate": []}
                for index in range(count):
                    ordered = tuple(rows) if index % 2 == 0 else tuple(reversed(rows))
                    visuals = {}
                    for variant in ordered:
                        row, pixels = browser_case(browser, origins[variant], mode, stage,
                                                  SOURCE if variant == "baseline" else expected, index == 0)
                        rows[variant].append(row)
                        visuals[variant] = pixels
                        print("HERO-TRIAL " + json.dumps({
                            "mode": name, "stage": stage, "variant": variant, "sample": index + 1, **row,
                        }), flush=True)
                    base, change = (rows[key][-1] for key in rows)
                    for field in ("width", "height", "fit", "position", "name", "heading"):
                        if base[field] != change[field]:
                            raise RuntimeError(f"Hero DOM parity failed for {name}/{stage}/{field}")
                    if index == 0:
                        print("VISUAL " + json.dumps({"mode": name, "stage": stage,
                                **compare_pixels(visuals["baseline"], visuals["candidate"])}), flush=True)
                    if stage == "spa" and selection != 2912:
                        old, new = [sum(row["docs_before_click"]["hero"].values()) for row in (base, change)]
                        if new >= old:
                            raise RuntimeError("No docs hero wire byte saving")
                result = {}
                for key in ("hero_paint_ms", "hero_decoded_ms", "lcp_ms"):
                    if stage == "spa" and key == "lcp_ms":
                        continue
                    timings = {variant: metrics([row[key] for row in data]) for variant, data in rows.items()}
                    first, second = (timings[variant] for variant in rows)
                    if second["median"] > first["median"] + 60 and second["range"][0] > first["range"][1]:
                        raise RuntimeError(f"Material isolated {name}/{stage}/{key} regression")
                    result[key] = timings
                print("HERO-COMPARE " + json.dumps({"mode": name, "stage": stage, "pairs": count,
                                                   "metrics": result}), flush=True)
    print("Verified hero transfer, original fallback, article and navigation parity, zero request and script errors.")


if __name__ == "__main__":
    main()
