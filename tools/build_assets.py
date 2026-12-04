#!/usr/bin/env python3
"""Deterministic zero-dependency assembler & drift checker for modular JS, CSS, and standalone CLI sources.

Why assemble instead of runtime multi-file loading?
- deploy/site.js & deploy/site.css stay single gzip-cached HTTP requests with zero extra roundtrips.
- tools/goldbach.py stays a single self-contained downloadable script (/downloads/goldbach-cli/goldbach.py).
- Maintainers and AI agents edit small focused modules under deploy/src/js/, deploy/src/css/, and tools/cli/.
- `ops/check.sh` runs `python3 tools/build_assets.py --check` to guarantee assembled outputs never drift.
"""

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]

BUNDLES = (
    ("deploy/src/js", "*.js", "deploy/site.js"),
    ("deploy/src/css", "*.css", "deploy/site.css"),
    ("tools/cli", "*.py", "tools/goldbach.py"),
)


def assemble_bundle(src_dir: Path, pattern: str) -> bytes:
    parts = sorted(src_dir.glob(pattern))
    if not parts:
        raise FileNotFoundError(f"No source parts matching {pattern} in {src_dir}")
    return b"".join(part.read_bytes() for part in parts)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Build or verify assembled Goldbach web/CLI assets.")
    parser.add_argument("--check", action="store_true", help="Fail if assembled files differ from modular sources.")
    args = parser.parse_args(argv)

    drifted = []
    for rel_src, pattern, rel_out in BUNDLES:
        src_dir = ROOT / rel_src
        out_path = ROOT / rel_out
        built = assemble_bundle(src_dir, pattern)
        if args.check:
            current = out_path.read_bytes() if out_path.exists() else b""
            if current != built:
                drifted.append(rel_out)
        else:
            mode = out_path.stat().st_mode if out_path.exists() else None
            out_path.write_bytes(built)
            if mode is not None:
                out_path.chmod(mode)
            print(f"Built {rel_out} ({len(built)} bytes from {len(list(src_dir.glob(pattern)))} modules)")

    if args.check:
        if drifted:
            print(
                "Asset bundle drift detected: " + ", ".join(drifted) + ". Run: python3 tools/build_assets.py",
                file=sys.stderr,
            )
            return 1
        print(f"OK: {len(BUNDLES)} assembled bundles match modular sources byte-for-byte.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
