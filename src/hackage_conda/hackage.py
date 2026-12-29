"""Hackage access. All HTTP goes through an injectable `fetch(url, accept)` callable."""

from __future__ import annotations

import hashlib
import io
import json
import re
import tarfile
import urllib.request
from collections.abc import Callable

from packaging.version import InvalidVersion, Version

BASE = "https://hackage.haskell.org"

Fetch = Callable[[str, str | None], bytes]


def http_get(url: str, accept: str | None = None) -> bytes:
    if not url.startswith("https://"):
        raise ValueError(f"refusing non-https URL: {url!r}")
    headers = {"User-Agent": "hackage2conda"}
    if accept:
        headers["Accept"] = accept
    req = urllib.request.Request(url, headers=headers)  # nosec B310 - https enforced above
    with urllib.request.urlopen(req, timeout=120) as resp:  # nosec B310  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected
        return resp.read()


def _vkey(v: str) -> tuple[int, Version]:
    try:
        return (1, Version(v))
    except InvalidVersion:
        return (0, Version("0"))


def _revision_numbers(data) -> list[int]:
    items = data.get("revisions", []) if isinstance(data, dict) else data
    nums: list[int] = []
    for it in items:
        if isinstance(it, dict) and "number" in it:
            nums.append(int(it["number"]))
        elif isinstance(it, int):
            nums.append(it)
    return nums


_LICENSE_NAME_RE = re.compile(r"^(licen[sc]e|copying)", re.IGNORECASE)
_BANNER_RE = re.compile(rb"licen[sc]e|copyright", re.IGNORECASE)
_SOURCE_EXTS = (".h", ".hpp", ".c", ".cc", ".cpp")
_HASKELL_EXTS = (".hs", ".lhs", ".hsc")
_HEAD_BYTES = 2048


def detect_vendored(files: dict[str, bytes]) -> dict[str, list[str]]:
    """Top-level dirs that look like vendored third-party code.

    `files` maps tarball-root-relative paths to the first bytes of C sources
    (b"" for any other file). A dir qualifies when it holds no Haskell sources
    and has its own LICENSE*/COPYING* file or a C source with a license banner.
    Returns {dir: [evidence paths]}.
    """
    dirs: dict[str, list[str]] = {}
    haskell: set[str] = set()
    for path in sorted(files):
        top, sep, rest = path.partition("/")
        if not sep:
            continue
        base = rest.rsplit("/", 1)[-1]
        if base.lower().endswith(_HASKELL_EXTS):
            haskell.add(top)
        is_license = bool(_LICENSE_NAME_RE.match(base))
        is_banner = base.lower().endswith(_SOURCE_EXTS) and bool(_BANNER_RE.search(files[path]))
        if is_license or is_banner:
            dirs.setdefault(top, []).append(path)
    return {d: paths[:3] for d, paths in dirs.items() if d not in haskell}


def vendored_from_tarball(data: bytes) -> dict[str, list[str]]:
    """detect_vendored over an in-memory .tar.gz; empty when it cannot be read."""
    files: dict[str, bytes] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                path = member.name.split("/", 1)[1] if "/" in member.name else member.name
                head = b""
                if path.lower().endswith(_SOURCE_EXTS):
                    fh = tf.extractfile(member)
                    head = fh.read(_HEAD_BYTES) if fh else b""
                files[path] = head
    except (tarfile.TarError, OSError, EOFError):
        return {}
    return detect_vendored(files)


class Hackage:
    def __init__(self, fetch: Fetch = http_get) -> None:
        self._fetch = fetch

    def latest_version(self, name: str) -> str:
        raw = self._fetch(f"{BASE}/package/{name}/preferred", "application/json")
        versions = json.loads(raw).get("normal-version") or []
        if not versions:
            raise ValueError(f"no versions found on Hackage for {name}")
        return max(versions, key=_vkey)

    def cabal_text(self, name: str, version: str) -> str:
        """Latest revision of the .cabal file."""
        url = f"{BASE}/package/{name}-{version}/{name}.cabal"
        return self._fetch(url, None).decode("utf-8")

    def tarball_sha256(self, name: str, version: str) -> str:
        url = f"{BASE}/package/{name}-{version}/{name}-{version}.tar.gz"
        return hashlib.sha256(self._fetch(url, None)).hexdigest()

    def tarball_sha256_and_vendored(
        self, name: str, version: str
    ) -> tuple[str, dict[str, list[str]]]:
        """One download: sha256 plus vendored-code dirs found in the tarball (kept in memory)."""
        url = f"{BASE}/package/{name}-{version}/{name}-{version}.tar.gz"
        data = self._fetch(url, None)
        return hashlib.sha256(data).hexdigest(), vendored_from_tarball(data)

    def latest_revision(self, name: str, version: str) -> int:
        """Highest revision number; 0 means the package was never revised."""
        url = f"{BASE}/package/{name}-{version}/revisions/"
        nums = _revision_numbers(json.loads(self._fetch(url, "application/json")))
        return max(nums) if nums else 0

    def latest_cabal_sha256(self, name: str, version: str) -> str:
        """sha256 of the latest-revision .cabal (the URL the recipe uses)."""
        url = f"{BASE}/package/{name}-{version}/{name}.cabal"
        return hashlib.sha256(self._fetch(url, None)).hexdigest()
