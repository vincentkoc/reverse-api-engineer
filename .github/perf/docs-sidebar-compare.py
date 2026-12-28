"""Compare eight paired Next.js builds on one runner."""

import hashlib
import re
import shutil
import statistics
import subprocess
import tempfile
import time
from pathlib import Path


PATCH = ".github/perf/docs-sidebar-cache.patch"
SOURCE = Path("src/lib/docs.ts")
PAIR_COUNT = 8
DOC_COUNT = 60


def export_manifest():
    """Compare emitted docs HTML and Flight payloads, ignoring only Next's build ID."""
    build_id = Path(".next/BUILD_ID").read_bytes().strip()
    if not build_id:
        raise RuntimeError("Next did not write a build ID")
    out = Path("out")
    docs = out / "docs"
    html = sorted(out.rglob("*.html"))
    doc_html = sorted(docs.rglob("index.html"))
    if len(doc_html) != DOC_COUNT:
        raise RuntimeError(f"Expected {DOC_COUNT} docs HTML files, got {len(doc_html)}")

    payloads = sorted(
        file for file in docs.rglob("*")
        if file.is_file() and file.suffix in (".html", ".txt", ".rsc")
    )
    return (
        [file.relative_to(out).as_posix() for file in html],
        {
            file.relative_to(out).as_posix(): hashlib.sha256(
                file.read_bytes().replace(build_id, b"<NEXT_BUILD_ID>")
            ).hexdigest()
            for file in payloads
        },
    )


def build_trial():
    for output in (Path(".next"), Path("out")):
        if output.exists():
            shutil.rmtree(output)
    for output in (Path("tsconfig.tsbuildinfo"), Path("next-env.d.ts")):
        output.unlink(missing_ok=True)

    with tempfile.TemporaryFile(mode="w+") as log:
        started = time.monotonic()
        build = subprocess.run(["pnpm", "build"], stdout=log, stderr=log, check=False)
        elapsed = time.monotonic() - started
        log.seek(0)
        result = log.read()
    if build.returncode:
        print(result, flush=True)
        raise RuntimeError(f"Build exited with status {build.returncode}")
    phase = re.search(r"Generating static pages .*? in ([\d.]+)s", result)
    if phase is None:
        raise RuntimeError("Next did not report completed static page generation")
    return elapsed, float(phase.group(1)), export_manifest()


def main():
    original = SOURCE.read_bytes()
    samples = {"baseline": [], "candidate": []}
    errors = {"baseline": 0, "candidate": 0}
    expected = None
    try:
        for pair in range(PAIR_COUNT):
            order = ["baseline", "candidate"]
            if pair % 2:
                order.reverse()
            for variant in order:
                SOURCE.write_bytes(original)
                try:
                    if variant == "candidate":
                        subprocess.run(
                            ["git", "-C", "..", "apply", "--unidiff-zero", "--whitespace=error", PATCH],
                            check=True,
                        )
                    wall, phase, manifest = build_trial()
                    print(f"Pair {pair + 1} {variant}: full export {wall:.3f} s; "
                          f"static page generation {phase:.3f} s", flush=True)
                    if expected is None:
                        expected = manifest
                    if manifest != expected:
                        before_files, after_files = expected[1], manifest[1]
                        paths = sorted(before_files.keys() | after_files.keys())
                        changed = [path for path in paths if before_files.get(path) != after_files.get(path)]
                        raise RuntimeError(f"Static export differs: route set equal={manifest[0] == expected[0]}, "
                                           f"{len(changed)} changed docs files, first paths={changed[:6]}")
                    samples[variant].append((wall, phase))
                    print(f"Verified {DOC_COUNT} docs pages, {len(manifest[1])} matching docs files", flush=True)
                except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
                    errors[variant] += 1
                    print(f"Pair {pair + 1} {variant} error: {error}", flush=True)
    finally:
        SOURCE.write_bytes(original)

    for variant, results in samples.items():
        print(f"{variant}: {len(results)} verified builds, {errors[variant]} errors")
        for offset, stage in enumerate(("full export", "static page generation")):
            values = [result[offset] for result in results]
            if values:
                print(f"{stage}: median {statistics.median(values):.3f} s; "
                      f"min {min(values):.3f} s; max {max(values):.3f} s")
    if errors["baseline"] or errors["candidate"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
