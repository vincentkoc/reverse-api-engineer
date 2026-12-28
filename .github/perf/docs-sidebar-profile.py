"""Run the full production site build with timing at the docs sidebar boundary."""

import json
import re
import statistics
import subprocess
import tempfile
import time
from collections import defaultdict
from pathlib import Path


def instrument(source: str) -> str:
    replacements = {
        "function readMeta(dir: string)": (
            "function readMeta(dir: string) {\n"
            "  return profileSidebarPhase('metaMs', () => readMetaUnprofiled(dir));\n"
            "}\n\nfunction readMetaUnprofiled(dir: string)"
        ),
        "export function getDocPage(slug: string[] | undefined): DocPage | null {": (
            "export function getDocPage(slug: string[] | undefined): DocPage | null {\n"
            "  return profileSidebarPhase('pageMs', () => getDocPageUnprofiled(slug));\n"
            "}\n\nfunction getDocPageUnprofiled(slug: string[] | undefined): DocPage | null {"
        ),
        "export function getDocTree(language: Language = 'en'): TreeNode[] {\n"
        "  return buildTree(language, []);\n}": """\
type SidebarProfile = { metaMs: number; pageMs: number };
let sidebarProfile: SidebarProfile | undefined;

function profileSidebarPhase<T>(phase: keyof SidebarProfile, read: () => T): T {
  const profile = sidebarProfile;
  if (!profile) return read();
  const start = performance.now();
  try {
    return read();
  } finally {
    profile[phase] += performance.now() - start;
  }
}

export function getDocTree(language: Language = 'en'): TreeNode[] {
  const profile = { metaMs: 0, pageMs: 0 };
  sidebarProfile = profile;
  const start = performance.now();
  try {
    return buildTree(language, []);
  } finally {
    const elapsedMs = performance.now() - start;
    sidebarProfile = undefined;
    console.error('DOCS_SIDEBAR_PROFILE ' + JSON.stringify({
      pid: process.pid, language, elapsedMs, ...profile,
    }));
  }
}""",
    }
    for before, after in replacements.items():
        if source.count(before) != 1:
            raise ValueError(f"Baseline source no longer matches {before!r}")
        source = source.replace(before, after, 1)
    return source


def main() -> None:
    source_path = Path("src/lib/docs.ts")
    original = source_path.read_bytes()
    events = []
    try:
        source_path.write_text(instrument(original.decode()), encoding="utf-8")
        with tempfile.TemporaryFile(mode="w+") as log:
            start = time.monotonic()
            build = subprocess.run(["pnpm", "build"], stdout=log, stderr=log, check=False)
            elapsed = time.monotonic() - start
            log.seek(0)
            for line in log:
                marker = re.search(r"DOCS_SIDEBAR_PROFILE (\{.*\})", line)
                if marker:
                    events.append(json.loads(marker[1]))
                else:
                    print(line.rstrip(), flush=True)
        if build.returncode:
            raise SystemExit(build.returncode)
    finally:
        source_path.write_bytes(original)

    route_files = sorted(Path("out/docs").rglob("index.html"))
    if not route_files or not events:
        raise RuntimeError("Static export did not produce both docs pages and timing samples")
    by_worker_language = defaultdict(list)
    for event in events:
        by_worker_language[(event["pid"], event["language"])].append(event["elapsedMs"])
    worker_totals = defaultdict(float)
    for (pid, language), samples in sorted(by_worker_language.items()):
        worker_totals[pid] += sum(samples)
        print(f"PID {pid} / {language}: {len(samples)} trees, "
              f"median {statistics.median(samples):.2f} ms, total {sum(samples):.2f} ms")
    print(f"Static export {elapsed:.3f} s, {len(route_files)} docs pages, zero build errors")
    print(f"Sidebar {len(events)} calls, {sum(e['elapsedMs'] for e in events):.2f} ms aggregate "
          f"across {len(worker_totals)} workers, max worker {max(worker_totals.values()):.2f} ms")
    print(f"Sidebar metadata files {sum(e['metaMs'] for e in events):.2f} ms, "
          f"page reads and frontmatter {sum(e['pageMs'] for e in events):.2f} ms")


if __name__ == "__main__":
    main()
