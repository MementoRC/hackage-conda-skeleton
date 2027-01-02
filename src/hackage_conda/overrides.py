"""Per-package overrides file (YAML)."""

from __future__ import annotations

from pathlib import Path

import yaml

ALLOWED_KEYS = {
    "flags",  # list of `./Setup configure` flags, e.g. ["-f-foo", "-f bar"]
    "flags_comment",  # one comment line above the configure call
    "extra_host",  # extra host requirements (raw strings)
    "extra_run",  # extra run requirements (raw strings)
    "pkgconf",  # bool, force pkgconf in build
    "patches",  # list of patch paths, relative to the recipe dir
    "license",
    "license_file",  # list of license files
    "summary",
    "description",  # literal block text
    "homepage",
    "repository",
    "maintainers",  # list of GitHub handles
    "skip_non_unix",  # bool, adds `skip: win`
    "pre_build",  # raw shell lines placed before the platform block of build.sh
    "dep_versions",  # {hackage-name: version} for haskell-* deps
    "drop_deps",  # hackage names to leave out of host/run (library deps only)
    "drop_tools",  # build tool names (tool package, or legacy tool name) to leave out of build
    "test",  # {main_hs, expected_output, packages, check_body}
}

TEST_KEYS = {"main_hs", "expected_output", "packages", "check_body"}


def load_overrides(path: str | Path | None) -> dict:
    if path is None:
        return {}
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return validate(data)


def validate(data: dict) -> dict:
    unknown = set(data) - ALLOWED_KEYS
    if unknown:
        raise ValueError(f"unknown override keys: {sorted(unknown)}")
    bad_test = set(data.get("test", {})) - TEST_KEYS
    if bad_test:
        raise ValueError(f"unknown override test keys: {sorted(bad_test)}")
    return data
