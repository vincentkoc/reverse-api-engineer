"""Compare eight paired Next.js builds on one runner."""

import re
import shutil
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

from docs_sidebar_parity import browser_manifest, check_manifest


PATCH = ".github/perf/docs-sidebar-cache.patch"
SOURCE = Path("src/lib/docs.ts")
PAIR_COUNT = 8
DOC_COUNT = 60


def export_manifest():
    build_id = Path(".next/BUILD_ID").read_text().strip()
    if not build_id:
        raise RuntimeError("Next did not write a build ID")
    return check_manifest(Path("out"), build_id, DOC_COUNT)


def differences(expected, actual):
    return [path for path in sorted(expected.keys() | actual.keys())
            if expected.get(path) != actual.get(path)]


def compare(expected, actual):
    if actual[:2] != expected[:2]:
        changed = differences(expected[1], actual[1])
        raise RuntimeError(f"Rendered output differs: route set equal={actual[0] == expected[0]}, "
                           f"{len(changed)} changed docs files, first paths={changed[:6]}")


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
    try:
        _, _, expected = build_trial()
        expected_browser = browser_manifest(Path("out"))
        _, _, control = build_trial()
        compare(expected, control)
        if browser_manifest(Path("out")) != expected_browser:
            raise RuntimeError("Client navigation differs between unchanged baseline controls")
        raw_changes = differences(expected[2], control[2])
        print(f"Unchanged A/A controls: {len(raw_changes)} HTML files vary before normalizing "
              f"Next inline Flight records; all {DOC_COUNT} docs DOMs, llms.txt and "
              "all three locale client navigation checks match", flush=True)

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
                    compare(expected, manifest)
                    if variant == "candidate" and pair == 0:
                        if browser_manifest(Path("out")) != expected_browser:
                            raise RuntimeError("Candidate differs in loopback client navigation")
                        print("Candidate browser navigation and hydrated content matched in all three locales",
                              flush=True)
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
