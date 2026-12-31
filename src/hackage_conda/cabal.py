"""Minimal .cabal parser: just the fields needed to draft a conda recipe.

Not a full cabal grammar. It understands top-level fields, the main library
stanza, common stanzas pulled in by `import:`, flag stanzas, the first
source-repository, and `if`/`else` nesting (recorded as condition strings).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_FIELD_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*)\s*:\s*(.*)$")
_IF_RE = re.compile(r"^if\b\s*(.*)$", re.IGNORECASE)
_ELSE_RE = re.compile(r"^else\b", re.IGNORECASE)
_DEP_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9-]*)(?::[A-Za-z0-9_-]+)?\s*(.*)$", re.DOTALL)
_DEP_REF_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9-]*)(?::([A-Za-z0-9_-]+))?")
_SUBLIB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_PKGCONFIG_RE = re.compile(r"^([^\s<>=^,]+)")

_LICENSES = {
    "BSD3": "BSD-3-Clause",
    "BSD2": "BSD-2-Clause",
    "GPL-2": "GPL-2.0-only",
    "GPL-3": "GPL-3.0-only",
    "LGPL-2.1": "LGPL-2.1-only",
    "LGPL-3": "LGPL-3.0-only",
    "PublicDomain": "LicenseRef-PublicDomain",
    "AllRightsReserved": "LicenseRef-AllRightsReserved",
}


@dataclass
class Dep:
    name: str
    constraint: str = ""
    condition: str | None = None


@dataclass
class Flag:
    name: str
    default: bool = True
    manual: bool = False


@dataclass
class Sublibrary:
    name: str
    deps: list[Dep] = field(default_factory=list)
    used: bool = False


@dataclass
class CabalInfo:
    name: str = ""
    version: str = ""
    synopsis: str = ""
    description: str = ""
    license: str = ""
    license_files: list[str] = field(default_factory=list)
    homepage: str = ""
    repository: str = ""
    deps: list[Dep] = field(default_factory=list)
    pkgconfig: list[str] = field(default_factory=list)
    extra_libraries: list[str] = field(default_factory=list)
    exposed_modules: list[str] = field(default_factory=list)
    c_sources: list[tuple[str, str | None]] = field(default_factory=list)
    flags: list[Flag] = field(default_factory=list)
    unconditional_modules: list[str] = field(default_factory=list)
    sublibraries: list[Sublibrary] = field(default_factory=list)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _blocks(text: str) -> list[tuple[str, list[str]]]:
    """Split into (header line, indented body lines) blocks at indent 0."""
    blocks: list[tuple[str, list[str]]] = []
    for raw in text.expandtabs(8).splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("--"):
            continue
        if _indent(raw) == 0:
            blocks.append((stripped, []))
        elif blocks:
            blocks[-1][1].append(raw)
    return blocks


def _entries(body: list[str]) -> list[tuple[str, str, tuple[str, ...]]]:
    """Fields of a stanza body as (key, value, conditions)."""
    out: list[tuple[str, str, tuple[str, ...]]] = []
    stack: list[tuple[int, str]] = []
    popped: dict[int, str] = {}
    cur: list = []  # [key, indent, parts, conds] or empty

    def flush() -> None:
        if cur:
            out.append((cur[0], "\n".join(cur[2]).strip(), cur[3]))
            cur.clear()

    for raw in body:
        ind = _indent(raw)
        s = raw.strip()
        if cur and ind > cur[1]:
            cur[2].append(s)
            continue
        flush()
        while stack and ind <= stack[-1][0]:
            i, c = stack.pop()
            popped[i] = c
        m = _IF_RE.match(s)
        if m:
            stack.append((ind, m.group(1).strip()))
            continue
        if _ELSE_RE.match(s):
            stack.append((ind, "not (" + popped.get(ind, "?") + ")"))
            continue
        m = _FIELD_RE.match(s)
        if m:
            parts = [m.group(2)] if m.group(2) else []
            cur.extend([m.group(1).lower(), ind, parts, tuple(c for _, c in stack)])
    flush()
    return out


def _expand(entries, commons, _seen: tuple[str, ...] = ()):
    out: list = []
    for e in entries:
        if e[0] == "import":
            for n in re.split(r"[,\s]+", e[1]):
                if n in _seen:
                    continue  # import cycle
                out.extend(
                    (k, v, e[2] + c)
                    for k, v, c in _expand(commons.get(n, []), commons, (*_seen, n))
                )
        else:
            out.append(e)
    return out


def _split_commas(value: str) -> list[str]:
    return [p.strip() for p in value.replace("\n", " ").split(",") if p.strip()]


def _cond(conds: tuple[str, ...]) -> str | None:
    return " && ".join(conds) if conds else None


def _parse_deps(entries, self_name: str) -> list[Dep]:
    found: dict[str, Dep] = {}
    for key, value, conds in entries:
        if key != "build-depends":
            continue
        for item in _split_commas(value):
            m = _DEP_RE.match(item)
            if not m or m.group(1) == self_name:
                continue
            name = m.group(1)
            cond = _cond(conds)
            if name not in found:
                found[name] = Dep(name, m.group(2).strip(), cond)
            elif cond is None:
                found[name].condition = None
            elif found[name].condition is not None and found[name].condition != cond:
                found[name].condition = f"({found[name].condition}) || ({cond})"
    return list(found.values())


def _sublib_refs(entries, self_name: str, known: set[str]) -> set[str]:
    """Sublibrary names referenced by build-depends as `<self>:<sub>` or a bare `<sub>`."""
    refs: set[str] = set()
    for key, value, _ in entries:
        if key != "build-depends":
            continue
        for item in _split_commas(value):
            m = _DEP_REF_RE.match(item)
            if not m:
                continue
            pkg, sub = m.groups()
            if sub is None and pkg in known:
                refs.add(pkg)
            elif sub in known and pkg == self_name:
                refs.add(sub)
    return refs


def _used_sublibs(main_entries, subs: dict[str, list], self_name: str) -> set[str]:
    """Sublibraries reachable from the main library's build-depends."""
    known = set(subs)
    used: set[str] = set()
    todo = _sublib_refs(main_entries, self_name, known)
    while todo:
        name = todo.pop()
        if name in used:
            continue
        used.add(name)
        todo |= _sublib_refs(subs[name], self_name, known) - used
    return used


def _unique(items: list[str]) -> list[str]:
    seen: list[str] = []
    for i in items:
        if i not in seen:
            seen.append(i)
    return seen


def normalise_repo(url: str) -> str:
    url = url.strip()
    if url.startswith("git://"):
        url = "https://" + url[len("git://") :]
    if url.endswith(".git"):
        url = url[: -len(".git")]
    return url.rstrip("/")


def parse_cabal(text: str) -> CabalInfo:
    fields: dict[str, list[str]] = {}
    commons: dict[str, list] = {}
    library: list = []
    sublibs: dict[str, list] = {}
    unsafe: set[str] = set()  # names we refuse to embed in the generated build script
    info = CabalInfo()
    for header, body in _blocks(text):
        m = _FIELD_RE.match(header)
        if m:
            key = m.group(1).lower()
            if key not in fields:
                parts = [m.group(2)] if m.group(2) else []
                fields[key] = parts + [line.strip() for line in body]
            continue
        words = header.split()
        kind = words[0].lower()
        if kind == "common" and len(words) > 1:
            commons[words[1]] = _entries(body)
        elif kind == "library" and len(words) == 1:
            library = _entries(body)
        elif kind == "library" and len(words) == 2:
            sublibs[words[1]] = _entries(body)
            if not _SUBLIB_NAME_RE.match(words[1]):
                unsafe.add(words[1])
        elif kind == "flag" and len(words) > 1:
            ent = {k: v for k, v, _ in _entries(body)}
            info.flags.append(
                Flag(
                    words[1],
                    default=ent.get("default", "true").strip().lower() == "true",
                    manual=ent.get("manual", "false").strip().lower() == "true",
                )
            )
        elif kind == "source-repository" and not info.repository:
            for k, v, _ in _entries(body):
                if k == "location":
                    info.repository = normalise_repo(v)
                    break

    def one(key: str) -> str:
        return " ".join(fields.get(key, [])).strip()

    info.name = one("name")
    info.version = one("version")
    info.synopsis = one("synopsis")
    desc: list[str] = []
    for part in fields.get("description", []):
        s = part.strip()
        if not desc and s in ("", "."):
            continue  # leading paragraph separators carry no text
        if s == ".":
            break
        desc.append(s)
    info.description = " ".join(desc).strip()
    lic = one("license")
    info.license = _LICENSES.get(lic, lic)
    files = fields.get("license-file", []) + fields.get("license-files", [])
    info.license_files = _unique([f for f in re.split(r"[,\s]+", " ".join(files)) if f])
    info.homepage = one("homepage")

    entries = _expand(library, commons)
    sub_entries = {n: _expand(e, commons) for n, e in sublibs.items()}
    used = _used_sublibs(entries, sub_entries, info.name) | unsafe  # never strip an unsafe name
    for n, e in sub_entries.items():
        deps = [d for d in _parse_deps(e, info.name) if d.name not in sublibs]
        info.sublibraries.append(Sublibrary(n, deps, n in used))
    # deps of used sublibraries are recipe deps; unused ones are stripped at build time
    used_entries = [x for n in sub_entries if n in used for x in sub_entries[n]]
    info.deps = [d for d in _parse_deps(entries + used_entries, info.name) if d.name not in sublibs]
    pc: list[str] = []
    libs: list[str] = []
    mods: list[tuple[str, str | None]] = []
    for key, value, conds in entries + used_entries:
        if key == "pkgconfig-depends":
            for item in _split_commas(value):
                pm = _PKGCONFIG_RE.match(item)
                if pm:
                    pc.append(pm.group(1))
        elif key == "extra-libraries":
            libs.extend(x for x in re.split(r"[,\s]+", value) if x)
        elif key == "c-sources":
            info.c_sources.extend((x, _cond(conds)) for x in re.split(r"[,\s]+", value) if x)
        elif key == "exposed-modules":
            mods.extend((x, _cond(conds)) for x in re.split(r"[,\s]+", value) if x)
    info.pkgconfig = _unique(pc)
    info.extra_libraries = _unique(libs)
    # unconditional modules first so the stub import is the most reliable one
    unconditional = [n for n, c in mods if c is None]
    conditional = [n for n, c in mods if c is not None]
    info.exposed_modules = unconditional + conditional
    info.unconditional_modules = unconditional
    return info
