"""Compare static docs HTML and exercise the built site's local Next navigation."""

import hashlib
import json
import re
import shutil
from functools import partial
from html.parser import HTMLParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit


# Next's inline Flight bootstrap is chunked and ordered by asynchronous
# rendering. Compare all other HTML, including metadata and structured data,
# and test the bootstrap and Flight responses in a real client separately.
NEXT_FLIGHT = re.compile(
    r"(?:\(self\.__next_f=self\.__next_f\|\|\[\]\)|self\.__next_f)\.push\(.*\);?",
    re.DOTALL,
)


class HtmlManifest(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.tokens = []
        self.script = None

    def handle_starttag(self, tag, attributes):
        if tag == "script":
            self.script = [self.get_starttag_text(), attributes, ""]
        else:
            self.tokens.append(self.get_starttag_text())

    def handle_startendtag(self, tag, attributes):
        self.tokens.append(self.get_starttag_text())

    def handle_endtag(self, tag):
        if tag == "script" and self.script is not None:
            start, attributes, contents = self.script
            if attributes or not NEXT_FLIGHT.fullmatch(contents):
                self.tokens.extend((start, contents, "</script>"))
            self.script = None
        else:
            self.tokens.append(f"</{tag}>")

    def handle_data(self, data):
        if self.script is None:
            self.tokens.append(data)
        else:
            self.script[2] += data

    def handle_comment(self, data):
        self.tokens.append(f"<!--{data}-->")

    def handle_decl(self, declaration):
        self.tokens.append(f"<!{declaration}>")

    def handle_entityref(self, name):
        self.tokens.append(f"&{name};")

    def handle_charref(self, name):
        self.tokens.append(f"&#{name};")


def check_manifest(out, build_id, doc_count):
    routes = sorted(file.relative_to(out).as_posix() for file in out.rglob("*.html"))
    docs = sorted((out / "docs").rglob("index.html"))
    if len(docs) != doc_count:
        raise RuntimeError(f"Expected {doc_count} docs HTML files, got {len(docs)}")
    rendered = {}
    wire = {}
    for file in docs:
        path = file.relative_to(out).as_posix()
        raw = file.read_text(encoding="utf-8").replace(build_id, "<NEXT_BUILD_ID>")
        parser = HtmlManifest()
        parser.feed(raw)
        parser.close()
        rendered[path] = hashlib.sha256(json.dumps(parser.tokens).encode()).hexdigest()
        wire[path] = hashlib.sha256(raw.encode()).hexdigest()
    rendered["llms.txt"] = hashlib.sha256((out / "llms.txt").read_bytes()).hexdigest()
    return routes, rendered, wire


class QuietStaticHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def browser_manifest(out):
    from playwright.sync_api import expect, sync_playwright

    chrome = shutil.which("google-chrome")
    if chrome is None:
        raise RuntimeError("Expected preinstalled runner Chrome")
    handler = partial(QuietStaticHandler, directory=str(out.resolve()))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        server.daemon_threads = True
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        origin = f"http://127.0.0.1:{server.server_port}"
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(executable_path=chrome)
                context = browser.new_context(viewport={"width": 1440, "height": 900})
                # The static syntax and browser checks never access external services.
                def local_only(route):
                    parts = urlsplit(route.request.url)
                    if (f"{parts.scheme}://{parts.netloc}" == origin
                            and route.request.method in ("GET", "HEAD")):
                        route.continue_()
                    else:
                        route.abort()

                context.route("**/*", local_only)
                manifest = {}
                for suffix in ("", "fr/", "zh/"):
                    page = context.new_page()
                    page.goto(f"{origin}/docs/{suffix}", wait_until="networkidle")
                    sidebar = page.locator("aside nav[lang]")
                    links = sidebar.locator("a")
                    hrefs = links.evaluate_all("links => links.map(link => link.getAttribute('href'))")
                    current = f"/docs/{suffix}".rstrip("/")
                    index = next((i for i, href in enumerate(hrefs)
                                  if href and href.startswith("/docs/") and href.rstrip("/") != current), None)
                    if index is None:
                        raise RuntimeError("Sidebar has no local internal link")
                    first_link = links.nth(index)
                    path = urlsplit(hrefs[index]).path.rstrip("/")
                    direct = context.new_page()
                    direct.goto(f"{origin}{path}/", wait_until="networkidle")
                    heading = direct.locator("main article h1").inner_text()
                    title = direct.title()
                    direct.close()
                    page.evaluate("window.__docsPerfNavigation = true")
                    first_link.click()
                    page.wait_for_url(lambda url: urlsplit(url).path.rstrip("/") == path)
                    expect(page.locator("main article h1")).to_have_text(heading)
                    expect(page).to_have_title(title)
                    if not page.evaluate("window.__docsPerfNavigation === true"):
                        raise RuntimeError("Docs link replaced the document instead of using client navigation")
                    manifest[suffix] = page.evaluate("""() => ({
                        pathname: location.pathname,
                        title: document.title,
                        article: document.querySelector("main article").innerText,
                        links: Array.from(document.querySelectorAll("aside nav[lang] a"),
                            a => [a.getAttribute("href"), a.innerText, a.className]),
                        metadata: Array.from(document.head.querySelectorAll(
                            "meta[name], link[rel=canonical], link[rel=alternate]"
                        ), el => Array.from(el.attributes, attr => [attr.name, attr.value])),
                    })""")
                    page.close()
                browser.close()
        finally:
            server.shutdown()
            worker.join()
    return manifest
