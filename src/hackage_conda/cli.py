"""hackage2conda command line."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .generate import generate_from_hackage, generate_offline, write_files
from .hackage import Hackage
from .overrides import load_overrides


def parse_spec(spec: str) -> tuple[str, str | None]:
    name, _, version = spec.partition("==")
    return name.strip(), (version.strip() or None)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="hackage2conda",
        description="Generate a conda-forge v1 recipe (haskell-<name>) from a Hackage package.",
    )
    p.add_argument("spec", help="Hackage package, optionally pinned: name or name==version")
    p.add_argument("-o", "--outdir", default=".", help="output directory (default: .)")
    p.add_argument("--overrides", help="per-package overrides YAML")
    p.add_argument(
        "--offline-cabal",
        help="use this .cabal file instead of fetching; hashes become placeholders",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    name, version = parse_spec(args.spec)
    ov = load_overrides(args.overrides)
    if args.offline_cabal:
        text = Path(args.offline_cabal).read_text(encoding="utf-8")
        info, files = generate_offline(text, version, ov)
        print("offline: sha256 values are placeholders, fill them in", file=sys.stderr)
    else:
        info, files = generate_from_hackage(name, version, Hackage(), ov)
    pkg_name = f"haskell-{info.name.lower()}"
    root = write_files(args.outdir, pkg_name, files)
    print(f"wrote {root}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
