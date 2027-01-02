"""Dependency mapping data: ghc boot packages and C library -> conda package."""

from __future__ import annotations

from pathlib import Path

import yaml

DATA_DIR = Path(__file__).parent / "data"


def load_boot_packages() -> set[str]:
    """Lower-cased names of ghc 9.10.3 boot packages."""
    names: set[str] = set()
    for line in (DATA_DIR / "ghc_9_10_3_boot.txt").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            names.add(line.lower())
    return names


PLATFORM_CLASSES = ("unix", "non-unix", "osx", "linux")

ToolEntry = str | dict[str, str | None] | None


def load_build_tools() -> dict[str, ToolEntry]:
    """Lower-cased build tool name -> conda package (None for tools that ship with ghc).

    A value may also be a mapping keyed by platform class (unix, non-unix, osx, linux) whose
    values are a conda name, None, or a `!todo: <message>` marker.
    """
    data = yaml.safe_load((DATA_DIR / "build_tools.yaml").read_text(encoding="utf-8"))
    for tool, value in data.items():
        if isinstance(value, dict) and not set(value) <= set(PLATFORM_CLASSES):
            raise ValueError(f"build tool {tool}: unknown platform class in {sorted(value)}")
    return {str(k).lower(): v for k, v in data.items()}


def load_c_libs() -> dict[str, str | None]:
    """C library name -> conda package (None for system libraries)."""
    data = yaml.safe_load((DATA_DIR / "c_libs.yaml").read_text(encoding="utf-8"))
    return {str(k): v for k, v in data.items()}
