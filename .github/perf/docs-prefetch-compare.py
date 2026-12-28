"""Run paired transfer and navigation checks against two compiled exports."""
import json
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

from playwright.sync_api import sync_playwright


HELPERS = runpy.run_path(str(Path(__file__).with_name("docs-prefetch-baseline.py")))
PROFILE = HELPERS["profile"]


@contextmanager
def serve(out):
    handler = partial(HELPERS["LocalStatic"], directory=str(out))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        server.daemon_threads = True
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def route_assets(out):
    return {"/" + file.relative_to(out).as_posix(): "/" + file.parent.relative_to(out).as_posix()
            for file in (out / "docs").rglob("*.txt")}


def check_static(baseline, candidate):
    paths = {file.relative_to(baseline) for file in (baseline / "docs").rglob("index.html")}
    changed_paths = {file.relative_to(candidate) for file in (candidate / "docs").rglob("index.html")}
    if len(paths) != 60 or paths != changed_paths:
        raise RuntimeError("Unchanged set of 60 static docs routes required")
    for path in sorted(paths):
        parts = []
        for out in (baseline, candidate):
            html = (out / path).read_text()
            values = []
            for pattern in (r"<title>.*?</title>", r"<main\b.*?</main>", r"<article\b.*?</article>"):
                match = re.search(pattern, html, re.DOTALL)
                if match is None:
                    raise RuntimeError(f"Published title or document markup missing from {path}")
                values.append(match[0])
            parts.append(values)
        if parts[0] != parts[1]:
            raise RuntimeError(f"Rendered docs content changed for {path}")
    if (baseline / "llms.txt").read_bytes() != (candidate / "llms.txt").read_bytes():
        raise RuntimeError("Docs index changed")
    print("Verified 60 emitted docs articles, HTML titles, and llms.txt", flush=True)


def stat(values):
    return {"median": statistics.median(values), "range": [min(values), max(values)]}


def pairs():
    for trial in range(4):
        for view, interaction in (("desktop", "hover"), ("desktop", "keyboard"),
                                  ("desktop", "cold"), ("mobile", "tap")):
            yield trial, "en", view, interaction
    for index, language in enumerate(("fr", "zh")):
        yield index, language, "desktop", "hover"
        yield index, language, "mobile", "tap"
    yield 0, "en", "desktop", "modifier"


def main():
    baseline, candidate = map(lambda name: Path(name).resolve(), sys.argv[1:])
    check_static(baseline, candidate)
    chrome = shutil.which("google-chrome")
    if chrome is None:
        raise RuntimeError("Expected the runner's Chrome binary")
    exports = {"baseline": baseline, "candidate": candidate}
    assets = {variant: route_assets(out) for variant, out in exports.items()}
    if assets["baseline"] != assets["candidate"] or not assets["baseline"]:
        raise RuntimeError("Compiled docs Flight routes changed")
    measurements = defaultdict(list)
    errors = 0
    with ExitStack() as stack:
        origins = {variant: stack.enter_context(serve(out)) for variant, out in exports.items()}
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(
            executable_path=chrome,
            args=[f"--proxy-server={origins['baseline']}", "--proxy-bypass-list=127.0.0.1",
                  "--disable-background-networking",
                  "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"],
        )
        stack.callback(browser.close)
        for trial, language, view, interaction in pairs():
            ordered = ["baseline", "candidate"] if trial % 2 == 0 else ["candidate", "baseline"]
            parity = {}
            for variant in ordered:
                row = PROFILE(browser, origins[variant], assets[variant], language, view,
                              exports[variant], interaction, parity=True)
                parity[variant] = row.pop("parity")
                if interaction != "modifier":
                    measurements[(language, view, interaction, variant)].append(row)
                    after = row["after_click"]
                    errors += after["http_errors"] + after["failed"] + row["page_errors"]
                    print("TRIAL " + json.dumps({"variant": variant, "trial": trial + 1, **row}), flush=True)
            if parity["baseline"] != parity["candidate"]:
                raise RuntimeError(f"Hydrated navigation differed for {language}/{view}/{interaction}")
    for (language, view, interaction, variant), rows in measurements.items():
        print("COMPARE " + json.dumps({
            "lang": language, "view": view, "interaction": interaction, "variant": variant,
            "trials": len(rows),
            "total_before_click": stat([row["before_click"]["encoded_bytes"] for row in rows]),
            "unvisited_before_click": stat([row["before_click"]["unused_sidebar_bytes"] for row in rows]),
            "click_ms": stat([row["click_ms"] for row in rows]),
        }), flush=True)
    print(f"Compared desktop hover, Tab/Enter, direct click, modifier click and mobile tap. "
          f"HTTP/network and JavaScript errors: {errors}.", flush=True)
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
