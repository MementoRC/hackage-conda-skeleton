"""Minimal .cabal parser: just the fields needed to draft a conda recipe.

Not a full cabal grammar. It understands top-level fields, the main library
stanza, common stanzas pulled in by `import:`, flag stanzas, the first
source-repository, and `if`/`else` nesting (recorded as condition strings).
"""

from __future__ import annotations

import itertools
import re
import warnings
from collections.abc import Collection
from dataclasses import dataclass, field

from .conditions import (
    BOOT_VERSIONS,
    GHC_VERSION,
    OSES,
    CondError,
    _tokens,
    condition_oses,
    version_in_range,
)

_FIELD_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*)\s*:\s*(.*)$")
_IF_RE = re.compile(r"^if\b\s*(.*)$", re.IGNORECASE)
_ELIF_RE = re.compile(r"^(?:elif|else\s+if)\b\s*(.*)$", re.IGNORECASE)
_ELSE_RE = re.compile(r"^else\b", re.IGNORECASE)
# Cabal lexer: `--` at the start of a token (start, after whitespace or `)`) is a comment
_TRAILING_COMMENT_RE = re.compile(r"(?:^|(?<=[\s)]))--.*$")


def _predicate(text: str) -> str:
    return _TRAILING_COMMENT_RE.sub("", text).strip()


# `pkg`, `pkg:lib` or `pkg:{libA, libB}`, then the version constraint
_DEP_RE = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9-]*)(?::(\{[^}]*\}|[A-Za-z0-9_-]+))?\s*(.*)$", re.DOTALL
)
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
    # (path, condition) for every source/include path of an active component
    source_refs: list[tuple[str, str | None]] = field(default_factory=list)
    flags: list[Flag] = field(default_factory=list)
    unconditional_modules: list[str] = field(default_factory=list)
    sublibraries: list[Sublibrary] = field(default_factory=list)
    # flag values that pruned a component at parse time
    pruned_flags: dict[str, bool] = field(default_factory=dict)
    # True when parsing dropped components or left sublibraries unused (so deps are missing)
    pruned: bool = False
    # appended last so positional construction with the earlier fields keeps working
    build_tools: list[Dep] = field(default_factory=list)


_OPTION_KEYS = frozenset(
    {
        "cc-options",
        "cpp-options",
        "cxx-options",
        "ld-options",
        "ghc-options",
        "ghc-prof-options",
        "ghc-shared-options",
        "asm-options",
        "cmm-options",
    }
)
# flag prefixes that glue a directory or file to the flag; longest first
_OPTION_PREFIXES = tuple(
    sorted(
        (
            "-I",
            "-L",
            "-i",
            "-iquote",
            "-isystem",
            "-idirafter",
            "-include",
            "-imacros",
            "-optc-I",
            "-optc-L",
            "-optP-I",
            "-optl-L",
            "-optl-I",
            "-optcxx-I",
            "-optCmm-I",
            "-optc-include",
            "-optP-include",
            "-Wl,-rpath,",
            "-rpath",
        ),
        key=len,
        reverse=True,
    )
)


def _option_paths(value: str) -> list[str]:
    """Candidate paths in compiler/linker option fields, over-inclusively.

    Every token is a candidate as is (covers `-I dir`, `-include path`, bare paths). Each token
    and each piece of it split on `=`, `,` and `:` (`-Wl,--version-script=dir/x.map`) is also a
    candidate with a known flag prefix stripped (`-Idir`, `-optc-Idir`).
    """
    out: list[str] = []
    for tok in _paths(value):
        out.append(tok)
        for piece in (tok, *filter(None, re.split(r"[=,:]", tok))):
            if piece != tok:
                out.append(piece)
            for pre in _OPTION_PREFIXES:
                if piece.startswith(pre) and len(piece) > len(pre):
                    out.append(piece[len(pre) :].removeprefix("="))
                    break
    return out


_PATH_KEYS = frozenset(
    {
        "c-sources",
        "cxx-sources",
        "asm-sources",
        "include-dirs",
        "install-includes",
        "includes",
        "hs-source-dirs",
        "js-sources",
        "cmm-sources",
        "extra-lib-dirs",
    }
)


_CONTROL_RE = re.compile(r"^(?:if|elif|else)\b", re.IGNORECASE)
_INDENT_CHARS = " \u00a0"
_QUOTED_RE = re.compile(r'"[^"]*"')
_uids = itertools.count()


class _Conds(tuple):
    """Nested conditions of an entry; `block` identifies the stanza/branch instances it sits in."""

    block: tuple[int, ...] = ()

    def __new__(cls, conds: tuple[str, ...] = (), block: tuple[int, ...] = ()) -> _Conds:
        obj = super().__new__(cls, conds)
        obj.block = block
        return obj


def _check_no_braces(text: str) -> None:
    """Reject brace-delimited layout; braces inside field values (continuation lines) are fine."""
    field_indent: int | None = None  # indent of the key line of the field being read
    for raw in text.expandtabs(8).splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("--"):
            continue
        ind = _indent(raw)
        if field_indent is not None and ind > field_indent:
            continue  # continuation of a field value (e.g. description code examples)
        m = _FIELD_RE.match(stripped)
        s = stripped if m else _QUOTED_RE.sub('""', _predicate(stripped))
        if not s:
            continue
        field_indent = ind if m else None
        braced = (
            s in ("{", "}")
            or s.startswith("}")
            or (m is None and s.endswith("{"))
            or (m is not None and m.group(2).startswith("{"))
            or (m is None and bool(_CONTROL_RE.match(s)) and ("{" in s or "}" in s))
        )
        if braced:
            raise ValueError(f"brace-delimited cabal sections are not supported: {s[:60]!r}")


def _paths(value: str) -> list[str]:
    """Cabal path list: `"quoted path"` is one item, otherwise commas/whitespace separate."""
    found = re.findall(r'"((?:[^"\\]|\\.)*)"|([^,\s"]+)', value, re.DOTALL)
    return [_decode_escapes(q) if q else p for q, p in found if q or p]


_ASCII_MNEMONICS = [
    *("NUL", "SOH", "STX", "ETX", "EOT", "ENQ", "ACK", "BEL", "BS", "HT", "LF", "VT", "FF", "CR"),
    *("SO", "SI", "DLE", "DC1", "DC2", "DC3", "DC4", "NAK", "SYN", "ETB", "CAN", "EM", "SUB"),
    *("ESC", "FS", "GS", "RS", "US", "SP"),
]
# SOH must be tried before SO (longest match), DEL is 127
_MNEMONIC_CODES = {**{n: i for i, n in enumerate(_ASCII_MNEMONICS)}, "DEL": 127}
_SINGLE_ESCAPES = {
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
    '"': '"',
    "'": "'",
    "&": "",
}
_PATH_ESCAPE_RE = re.compile(
    r"\\(?:(?P<gap>\s+\\)"
    r"|(?P<num>[0-9]+|x[0-9A-Fa-f]+|o[0-7]+)"
    r"|(?P<mn>" + "|".join(sorted(_MNEMONIC_CODES, key=len, reverse=True)) + r")"
    r"|\^(?P<ctl>[@A-Z\[\\\]^_])"
    r"|(?P<one>[abfnrtv\\\"'&]))"
)


def _decode_escape(m: re.Match[str]) -> str:
    if m.group("gap") is not None:  # string gap: backslash, whitespace, backslash
        return ""
    if (num := m.group("num")) is not None:
        code = int(num[1:], 16) if num[0] == "x" else int(num[1:], 8) if num[0] == "o" else int(num)
        return chr(code) if code <= 0x10FFFF else m.group(0)
    if (mn := m.group("mn")) is not None:
        return chr(_MNEMONIC_CODES[mn])
    if (ctl := m.group("ctl")) is not None:
        return chr(ord(ctl) - 64)
    return _SINGLE_ESCAPES[m.group("one")]


def _decode_escapes(s: str) -> str:
    """Decode Haskell string escapes as Cabal's string parser does; unknown ones stay literal."""
    return _PATH_ESCAPE_RE.sub(_decode_escape, s)


def _indent(line: str) -> int:
    """Leading indentation as the Cabal lexer counts it: spaces and non-breaking spaces."""
    return len(line) - len(line.lstrip(_INDENT_CHARS))


def _blocks(text: str) -> list[tuple[str, list[str]]]:
    """Split into (header line, indented body lines) blocks at indent 0."""
    blocks: list[tuple[str, list[str]]] = []
    for raw in text.expandtabs(8).splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("--"):
            continue
        if _indent(raw) == 0:
            # `--` is literal in field values; only section headers take trailing comments
            blocks.append((stripped if _FIELD_RE.match(stripped) else _predicate(stripped), []))
        elif blocks:
            blocks[-1][1].append(raw)
    return blocks


def _entries(body: list[str]) -> list[tuple[str, str, tuple[str, ...]]]:
    """Fields of a stanza body as (key, value, conditions)."""
    out: list[tuple[str, str, tuple[str, ...]]] = []
    stack: list[tuple[int, str, int]] = []
    chains: dict[int, list[str]] = {}  # indent -> predicates of the open if/elif chain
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
            stack.pop()
        for deeper in [i for i in chains if i > ind]:
            del chains[deeper]  # a nested chain ends with its block
        m = _IF_RE.match(s)
        if m:
            pred = _predicate(m.group(1))
            chains[ind] = [pred]
            stack.append((ind, pred, next(_uids)))
            continue
        m = _ELIF_RE.match(s)
        if m:
            pred = _predicate(m.group(1))
            prior = chains.get(ind, ["?"])
            chains[ind] = [*prior, pred]
            stack.append((ind, f"({pred}) && {_negate(prior)}", next(_uids)))
            continue
        if _ELSE_RE.match(s):
            stack.append((ind, _negate(chains.pop(ind, ["?"])), next(_uids)))
            continue
        chains.pop(ind, None)
        m = _FIELD_RE.match(s)
        if m:
            parts = [m.group(2)] if m.group(2) else []
            conds = _Conds(tuple(c for _, c, _ in stack), tuple(u for _, _, u in stack))
            cur.extend([m.group(1).lower(), ind, parts, conds])
    flush()
    return out


def _import_names(value: str) -> list[str]:
    """Common stanza names of an `import:` field; a quoted name is one token, as is."""
    return [q or p for q, p in re.findall(r'"([^"]*)"|([^,\s"]+)', value) if q or p]


def _expand(entries, commons, _seen: tuple[str, ...] = ()):
    out: list = []
    for e in entries:
        if e[0] == "import":
            for n in _import_names(e[1]):
                if n in _seen:
                    continue  # import cycle
                uid = next(_uids)  # each import is its own block, apart from the importer's
                out.extend(
                    (k, v, _Conds(e[2] + c, (*e[2].block, uid, *c.block)))
                    for k, v, c in _expand(commons.get(n, []), commons, (*_seen, n))
                )
        else:
            out.append(e)
    return out


def _negate(preds: list[str]) -> str:
    """Negation of "any of these predicates holds"."""
    if len(preds) == 1:
        return f"!({preds[0]})"
    return "!(" + " || ".join(f"({p})" for p in preds) + ")"


def _split_commas(value: str) -> list[str]:
    """Split on commas outside `{...}`, so `pkg:{a, b}` stays one item."""
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    for ch in value.replace("\n", " "):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return [p.strip() for p in parts if p.strip()]


def _cond(conds: tuple[str, ...]) -> str | None:
    """Conjunction of nested conditions; each is parenthesised so `||` keeps its scope."""
    if len(conds) > 1:
        return " && ".join(f"({c})" for c in conds)
    return conds[0] if conds else None


_CABAL_VERSION_RE = re.compile(r"\d+(?:\.\d+)*")
_CABAL_LOWER_RE = re.compile(r"(?:\^>=|>=|==|>)\s*(\d+(?:\.\d+)*)")
# From cabal-version 3.4 a bare `build-depends: foo` always names the external package
_BARE_EXTERNAL_FROM = (3, 4)


def _cabal_version(value: str) -> tuple[int, ...]:
    """Spec version of the cabal-version field.

    A bare version is itself; a legacy range (`>=1.10`, `<3.4 && >=2.0`) is its highest lower
    bound (`>=`, `==`, `^>=`, `>`). () when absent or without a lower bound (pre-3.4 rules).
    """
    text = value.strip()
    if _CABAL_VERSION_RE.fullmatch(text):
        return tuple(int(x) for x in text.split("."))
    bounds = [tuple(int(x) for x in b.split(".")) for b in _CABAL_LOWER_RE.findall(text)]
    return max(bounds) if bounds else ()


def _add_dep(found: dict[str, Dep], name: str, constraint: str, cond: str | None) -> None:
    """Record a dependency, widening the condition of an earlier occurrence."""
    if name not in found:
        found[name] = Dep(name, constraint, cond)
    elif cond is None:
        found[name].condition = None
    elif found[name].condition is not None and found[name].condition != cond:
        found[name].condition = f"({found[name].condition}) || ({cond})"


def _dep_members(pkg: str, qual: str | None) -> list[str]:
    """Library members a dependency names: a bare `pkg` is the main library (`pkg`)."""
    if qual is None:
        return [pkg]
    names = qual.strip("{}").split(",") if qual.startswith("{") else [qual]
    return [n.strip() for n in names if n.strip()]


def _parse_deps(entries, self_name: str, local: Collection[str] = ()) -> list[Dep]:
    """Dependencies, leaving out the package itself and bare references to its sublibraries.

    `local` holds the names a bare dependency refers to internally; empty from cabal-version 3.4.
    """
    found: dict[str, Dep] = {}
    for key, value, conds in entries:
        if key != "build-depends":
            continue
        for item in _split_commas(value):
            m = _DEP_RE.match(item)
            if not m or m.group(1) == self_name:
                continue
            name = m.group(1)
            # an internal name shadows only the package's main-library member: `foo`, `foo:foo`.
            # Any other member (`foo:bar`) still needs the external package.
            if name in local and all(x == name for x in _dep_members(name, m.group(2))):
                continue
            _add_dep(found, name, m.group(3).strip(), _cond(conds))
    return list(found.values())


# Cabal's legacy exe name: alphanumerics, `_` and `+`, joined by single hyphens; may be quoted
_TOOL_NAME = r"[A-Za-z0-9_+]+(?:-[A-Za-z0-9_+]+)*"
_TOOL_RE = re.compile(rf'^"?({_TOOL_NAME})(?::({_TOOL_NAME}))?"?\s*(.*)$', re.DOTALL)


def _parse_tools(entries, self_name: str, local_exes: Collection[str] = ()) -> list[Dep]:
    """Build tools from `build-tool-depends` (`pkg:exe range`) and legacy `build-tools`.

    A tool of this package itself (`self:exe`, or a bare name of one of its executables) is
    skipped; a bare name equal to the package name is kept unless such an executable exists.
    Dep.name is the tool's package (legacy bare names are the tool name).
    """
    found: dict[str, Dep] = {}
    for key, value, conds in entries:
        if key not in ("build-tool-depends", "build-tools"):
            continue
        for item in _split_commas(value):
            m = _TOOL_RE.match(item)
            if not m:
                continue
            name, exe = m.group(1), m.group(2)
            if name == self_name if exe is not None else name in local_exes:
                continue
            _add_dep(found, name, m.group(3).strip().strip('"').strip(), _cond(conds))
    return list(found.values())


def _sublib_refs(
    entries, self_name: str, known: set[str], bare_known: set[str] | None = None
) -> set[str]:
    """Sublibrary names referenced by build-depends as `<self>:<sub>` or a bare `<sub>`.

    `bare_known` are the names a bare `<sub>` resolves to (default `known`; empty from
    cabal-version 3.4, where a bare name is always the external package).
    """
    bare = known if bare_known is None else bare_known
    refs: set[str] = set()
    for key, value, _ in entries:
        if key != "build-depends":
            continue
        for item in _split_commas(value):
            m = _DEP_RE.match(item)
            if not m:
                continue
            pkg, qual = m.group(1), m.group(2)
            members = _dep_members(pkg, qual)
            if pkg in bare and pkg in members:  # the internal name shadows the main-library member
                refs.add(pkg)
            if qual is not None and pkg == self_name:
                refs.update(n for n in members if n in known)
    return refs


def _used_sublibs(
    root_entries,
    subs: dict[str, list],
    self_name: str,
    bare_internal: bool = True,
    kept: Collection[str] = (),
) -> set[str]:
    """Sublibraries reachable from the root components' build-depends and from `kept`.

    Public sublibraries not used by any buildable component are stripped by design (recipes
    ship only what the package's own components need). `kept` sublibraries are retained
    regardless, so their own references count.
    """
    known = set(subs)
    bare = known if bare_internal else set()
    used: set[str] = set()
    todo = _sublib_refs(root_entries, self_name, known, bare) | (set(kept) & known)
    while todo:
        name = todo.pop()
        if name in used:
            continue
        used.add(name)
        todo |= _sublib_refs(subs[name], self_name, known, bare) - used
    return used


def is_c_lib_flag(name: str) -> bool:
    """Flags the system-C-lib rule targets: `pkg-config` and `bundled-c-*`."""
    return name == "pkg-config" or name.startswith("bundled-c-")


def _prune_flags(entries, manual: dict[str, bool]) -> frozenset[str] | None:
    """Conservative pruning: None keeps the component, else the flags the decision used.

    Over-inclusion is safe, under-inclusion breaks builds, so a component is dropped only for
    a `buildable: False` that is unconditional, or conditional purely on flags with a definite
    value (override or default) that make it hold. build.sh pins every flag to that value, so
    Cabal's solver cannot flip automatic flags either.
    impl() (version handling is deferred), os(), arch(), compound or unparsable conditions
    never drive pruning.
    """
    # repeated `buildable:` in one stanza/branch: the last value wins. Separate blocks (distinct
    # `if` blocks, imported common stanzas) combine with AND, as Cabal does, so each block's
    # last value stands on its own.
    last: dict[tuple[int, ...], str] = {}
    for key, value, conds in entries:
        if key == "buildable":
            last[conds.block] = value.strip().lower()
    for key, _value, conds in entries:
        if key != "buildable" or last[conds.block] != "false":
            continue
        cond = _cond(conds)
        if cond is None:
            return frozenset()
        try:
            toks = _tokens(cond)
            if any(k in ("os", "arch", "impl") for k, _ in toks):
                continue
            used = {str(a).lower() for k, a in toks if k == "flag"}
            if not used <= manual.keys():
                continue
            if condition_oses(cond, manual) == frozenset(OSES):
                return frozenset(used)
        except CondError:
            continue
    return None


@dataclass
class _Parts:
    """Expanded components plus what the flag settlement needs, shared by the boot trials and
    by the final parse so both see the same retained components and flag values."""

    library: list
    sublibs: dict[str, list]
    others: dict[str, list]
    name: str
    unsafe: set[str]
    rule_active: bool
    c_libs: dict
    overridden: frozenset[str]
    prune: bool = True
    bare_internal: bool = True  # cabal-version < 3.4: a bare build-depends name may be a sublib


@dataclass
class _Settled:
    vals: dict[str, bool]  # effective flag values, system-C-lib rule applied
    live_subs: dict[str, list]
    live_others: dict[str, list]
    used: set[str]  # retained sublibraries
    pruned: set[str]  # flags a pruning decision relied on


def _settle(parts: _Parts, base: dict[str, bool]) -> _Settled:
    """Retained components and effective flag values for `base` (defaults, overrides applied).

    Pruning sees only definite values: flags the system-C-lib rule may flip are unknown unless
    overridden. The retained components then decide whether a mapped C library is present, which
    decides those flags' effective values (as `generate.resolve_flags` does at render time).
    """
    definite = {
        n: v
        for n, v in base.items()
        if not (parts.rule_active and is_c_lib_flag(n) and n not in parts.overridden)
    }
    pruned: set[str] = set()

    def keep(entries: list) -> bool:
        flags = _prune_flags(entries, definite) if parts.prune else None
        if flags is not None:
            pruned.update(flags)
        return flags is None

    live_subs = {n: e for n, e in parts.sublibs.items() if keep(e)}
    live_others = {k: e for k, e in parts.others.items() if keep(e)}
    roots = parts.library + [x for e in live_others.values() for x in e]
    # patches in play: strip nothing, so every sublibrary is kept; unsafe ones are always kept
    kept = set(live_subs) if not parts.prune else parts.unsafe
    used = _used_sublibs(roots, live_subs, parts.name, parts.bare_internal, kept) | parts.unsafe
    vals = dict(base)
    retained = [parts.library, *live_others.values(), *(live_subs.get(n, []) for n in used)]
    if parts.rule_active and _any_mapped_c_lib(retained, parts.c_libs):
        vals.update(
            (n, n == "pkg-config") for n in vals if is_c_lib_flag(n) and n not in parts.overridden
        )
    return _Settled(vals, live_subs, live_others, used, pruned)


def _unbuildable_oses(entries, vals: dict[str, bool], anywhere: bool) -> frozenset[str]:
    """OSes on which the component is certainly (`anywhere`) or possibly (else) not buildable.

    `anywhere` (veto side) counts an OS only if every architecture is unbuildable; otherwise
    (trigger side) an OS counts if any architecture is, and an unevaluable condition counts on
    every OS, so the trigger stays conservative.
    """
    last: dict[tuple[int, ...], str] = {}
    for key, value, conds in entries:
        if key == "buildable":
            last[conds.block] = value.strip().lower()
    out: set[str] = set()
    for key, _value, conds in entries:
        if key != "buildable" or last[conds.block] != "false":
            continue
        cond = _cond(conds)
        if cond is None:
            return frozenset(OSES)
        try:
            out |= condition_oses(cond, vals, any_arch=not anywhere)
        except CondError:
            if not anywhere:
                return frozenset(OSES)
    return frozenset(out)


def _boot_violations(
    parts: _Parts, base: dict[str, bool], anywhere: bool = False
) -> dict[str, set[tuple[str, str, str]]]:
    """Boot-library bounds the package cannot meet under flag values `base`, per OS.

    Entries are (component name, dependency, condition). A build-depends on a boot library
    whose range excludes the boot version counts on an OS only if its condition is active
    there and its component is buildable there (buildable: may sit under os() conditions).
    Strict mode needs every architecture to agree; with `anywhere` an OS counts if any
    architecture qualifies. Unknown packages and unevaluable conditions never count.
    """
    s = _settle(parts, base)
    vals, live_subs, live_others, used = s.vals, s.live_subs, s.live_others, s.used
    library = parts.library
    comps = [("library", library)]
    comps += [(k, e) for k, e in sorted(live_others.items())]
    comps += [(f"sublibrary {n}", live_subs.get(n, [])) for n in sorted(used)]
    out: dict[str, set[tuple[str, str, str]]] = {o: set() for o in OSES}
    for label, entries in comps:
        if parts.prune and _prune_flags(entries, vals) is not None:
            continue  # not buildable under this assignment
        buildable = (
            frozenset(OSES) - _unbuildable_oses(entries, vals, anywhere)
            if parts.prune
            else frozenset(OSES)
        )
        if not buildable:
            continue
        for key, value, conds in entries:
            if key != "build-depends":
                continue
            for item in _split_commas(value):
                m = _DEP_RE.match(item)
                if not m or m.group(1).lower() not in BOOT_VERSIONS:
                    continue
                # a qualified ref counts only when every member is the main library (`base:base`)
                if any(
                    x.lower() != m.group(1).lower() for x in _dep_members(m.group(1), m.group(2))
                ):
                    continue
                active = _active_oses(conds, vals, anywhere) & buildable
                if not active:
                    continue
                try:
                    ok = version_in_range(
                        m.group(3), BOOT_VERSIONS[m.group(1).lower()], allow_sets=True
                    )
                except CondError:
                    continue
                if not ok:
                    for o in active:
                        out[o].add((label, item, _cond(conds) or ""))
    return out


def _base_vals(info: CabalInfo, overrides: dict[str, bool]) -> dict[str, bool]:
    """Flag defaults with overrides on top (override > default)."""
    vals = {f.name: f.default for f in info.flags}
    vals.update((n, on) for n, on in overrides.items() if n in vals)
    return vals


def _flip_boot_impossible_flags(info: CabalInfo, overrides: dict[str, bool], parts: _Parts) -> None:
    """Flip automatic flags whose default cannot build against the GHC boot libraries.

    Cabal's solver would flip them, but build.sh pins every flag. Flags are judged one at a
    time in name order, the others at their effective value (override > system-C-lib rule >
    default, the rule judged on the retained components). A flag is flipped only if its current
    value has a boot-bound violation and the other value leaves none at all. Never raises:
    otherwise the default stays (the build then fails at solve) and a warning names the flag.
    Manual, overridden and C-lib flags are left alone.
    """
    vals = _base_vals(info, overrides)
    for f in sorted(info.flags, key=lambda x: x.name):
        if f.manual or f.name in overrides or is_c_lib_flag(f.name):
            continue
        as_is = _boot_violations(parts, vals)
        if not all(as_is.values()):
            continue  # no violation on some OS: nothing forces a flip
        alt = {**vals, f.name: not vals[f.name]}
        flipped = _boot_violations(parts, alt)
        if flipped == as_is:
            continue  # the flag is not involved in the violations
        # trigger needs a violation on every OS; the veto needs one on any OS
        if any(flipped.values()) or any(_boot_violations(parts, alt, anywhere=True).values()):
            ghc = ".".join(map(str, GHC_VERSION))
            warnings.warn(
                f"automatic flag {f.name}: flipping it does not make the package build "
                f"against the GHC {ghc} boot libraries; keeping the default, choose values "
                f"with a flags override if the solve fails (-f {f.name} or -f -{f.name})",
                stacklevel=2,
            )
            continue
        f.default = vals[f.name] = not vals[f.name]


def _active_oses(conds: tuple[str, ...], vals: dict[str, bool], any_arch: bool) -> frozenset[str]:
    """OSes on which the condition holds (on some architecture with `any_arch`)."""
    cond = _cond(conds)
    if cond is None:
        return frozenset(OSES)
    try:
        return condition_oses(cond, vals, any_arch=any_arch)
    except CondError:
        return frozenset()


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


def _unquote(word: str) -> str:
    if len(word) >= 2 and word[0] == word[-1] == '"':  # apostrophes are literal characters
        return word[1:-1]
    return word


def _any_mapped_c_lib(entries_lists: Collection[list], c_libs: dict) -> bool:
    """Whether any component names a C library that `c_libs` maps to a conda package."""
    for entries in entries_lists:
        for key, value, _ in entries:
            if key == "pkgconfig-depends":
                matches = (_PKGCONFIG_RE.match(i) for i in _split_commas(value))
                names = [pm.group(1) for pm in matches if pm]
            elif key == "extra-libraries":
                names = [x for x in re.split(r"[,\s]+", value) if x]
            else:
                continue
            if any(c_libs.get(n) for n in names):
                return True
    return False


def _header_words(header: str) -> list[str]:
    """Section header tokens; a double-quoted name (spaces and braces included) is one token."""
    return re.findall(r'"[^"]*"|\S+', header)


def parse_cabal(
    text: str,
    flag_overrides: Collection[tuple[str, bool]] = (),
    prune: bool = True,
    c_libs: dict | None = None,
) -> CabalInfo:
    """Parse cabal text. `flag_overrides` (name, enabled) sit over the flag defaults when
    deciding which components are non-buildable. `prune=False` keeps every component (used when
    patches may change the .cabal file Setup reads). `c_libs` (C library -> conda package) lets
    the boot-library check see the system-C-lib rule's effect on pkg-config style flags."""
    fields: dict[str, list[str]] = {}
    commons: dict[str, list] = {}
    library: list = []
    sublibs: dict[str, list] = {}
    executables: list[list] = []
    foreign: list[list] = []
    other_names: list[str] = []
    foreign_names: list[str] = []
    exe_names: set[str] = set()
    unsafe: set[str] = set()  # names we refuse to embed in the generated build script
    info = CabalInfo()
    _check_no_braces(text)
    for header, body in _blocks(text):
        m = _FIELD_RE.match(header)
        if m:
            key = m.group(1).lower()
            if key not in fields:
                parts = [m.group(2)] if m.group(2) else []
                fields[key] = parts + [line.strip() for line in body]
            continue
        unquoted = _QUOTED_RE.sub('""', header)
        if "{" in unquoted or "}" in unquoted:
            raise ValueError(f"brace-delimited cabal sections are not supported: {header[:60]!r}")
        words = _header_words(header)
        kind = words[0].lower()
        if kind == "common" and len(words) > 1:
            commons[_unquote(words[1])] = _entries(body)
        elif kind == "library" and len(words) == 1:
            library = _entries(body)
        elif kind == "library" and len(words) == 2:
            # key by the unquoted name (what `pkg:name` references); the header token decides
            # safety, so a quoted name (not stripped by the awk match) is never stripped
            sub_name = _unquote(words[1])
            sublibs[sub_name] = _entries(body)
            if not _SUBLIB_NAME_RE.match(words[1]):
                unsafe.add(sub_name)
        elif kind == "executable" and len(words) > 1:
            executables.append(_entries(body))
            other_names.append(f"executable {words[1]}")
            exe_names.add(_unquote(words[1]))
        elif kind == "foreign-library" and len(words) > 1:
            foreign.append(_entries(body))
            foreign_names.append(f"foreign-library {words[1]}")
        elif kind == "flag" and len(words) > 1:
            ent = {k: v for k, v, _ in _entries(body)}
            info.flags.append(
                Flag(
                    _unquote(words[1]).lower(),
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
    info.license_files = _unique(_paths("\n".join(files)))
    info.homepage = one("homepage")
    # package-level files that may live under a vendored dir (extra-source-files and
    # extra-doc-files are sdist-only, so they do not count)
    data_dir = "/".join(_paths(" ".join(fields.get("data-dir", []))))
    data_dir = data_dir.removeprefix("./").strip("/") if data_dir != "." else ""
    for p in _paths("\n".join(fields.get("data-files", []))):
        info.source_refs.append((f"{data_dir}/{p}" if data_dir else p, None))
    info.source_refs.extend((p, None) for p in info.license_files)

    overrides = {n.lower(): on for n, on in flag_overrides}
    expanded_others: dict[str, list] = {}
    for label, e in zip(other_names + foreign_names, executables + foreign, strict=True):
        key = label
        while key in expanded_others:
            key += "'"
        expanded_others[key] = _expand(e, commons)
    comps = _Parts(
        library=_expand(library, commons),
        sublibs={n: _expand(e, commons) for n, e in sublibs.items()},
        others=expanded_others,
        name=info.name,
        unsafe=unsafe,
        rule_active=any(f.name == "pkg-config" for f in info.flags),
        c_libs=c_libs or {},
        overridden=frozenset(overrides),
        prune=prune,
        bare_internal=_cabal_version(one("cabal-version")) < _BARE_EXTERNAL_FROM,
    )
    if prune:  # patches may rewrite bounds, so their presence (prune=False) skips the check
        _flip_boot_impossible_flags(info, overrides, comps)
    # The same settlement the boot trials used: every flag is pinned in build.sh, so pruning
    # sees definite values (override, else default), flags the system-C-lib rule may flip being
    # unknown without an override; the rule is then judged on the retained components.
    settled = _settle(comps, _base_vals(info, overrides))
    # render_package checks these against its overrides (see there)
    info.pruned_flags.update({n: settled.vals[n] for n in settled.pruned})

    entries = comps.library
    sub_entries = {n: settled.live_subs.get(n, []) for n in sublibs}
    # Reachability roots: the main library plus every executable and foreign library. build.sh
    # runs a plain `Setup configure`/`build` with no --disable-executables, so Cabal configures
    # and builds those components and demands the sublibraries they use; stripping one would
    # break the build. Tests and benchmarks are not enabled by default, so they are not roots
    # (which is what strips e.g. a benchmarks-only sublibrary). Only the main library's own deps
    # and the retained sublibraries' deps become recipe deps (see used_entries below).
    extra_roots = [x for e in settled.live_others.values() for x in e]
    roots = entries + extra_roots
    used = settled.used
    bare_local = sublibs if comps.bare_internal else {}
    for n, e in sub_entries.items():
        info.sublibraries.append(Sublibrary(n, _parse_deps(e, info.name, bare_local), n in used))
    # deps of used sublibraries are recipe deps; unused ones are stripped at build time
    used_entries = [x for n in sub_entries if n in used for x in sub_entries[n]]
    # executables and foreign libraries are built too, so their deps and native metadata count
    info.deps = _parse_deps(roots + used_entries, info.name, bare_local)
    info.build_tools = _parse_tools(roots + used_entries, info.name, exe_names)
    # any dropped component (flag-pruned or unconditionally unbuildable, executables and foreign
    # libraries included) leaves deps missing, whether or not a flag decided it
    dropped_others = len(settled.live_others) < len(comps.others)
    info.pruned = prune and (
        bool(info.pruned_flags)
        or dropped_others
        or len(settled.live_subs) < len(sublibs)
        or any(not s.used for s in info.sublibraries)
    )
    pc: list[str] = []
    libs: list[str] = []
    mods: list[tuple[str, str | None]] = []
    for key, value, conds in roots + used_entries:
        if key == "pkgconfig-depends":
            for item in _split_commas(value):
                pm = _PKGCONFIG_RE.match(item)
                if pm:
                    pc.append(pm.group(1))
        elif key == "extra-libraries":
            libs.extend(x for x in re.split(r"[,\s]+", value) if x)
        elif key == "c-sources":
            info.c_sources.extend((x, _cond(conds)) for x in _paths(value))
        if key in _PATH_KEYS:
            info.source_refs.extend((x, _cond(conds)) for x in _paths(value))
        elif key in _OPTION_KEYS:
            info.source_refs.extend((x, _cond(conds)) for x in _option_paths(value))
    # smoke-test imports: only the main library's modules (sublibraries may not be importable)
    for key, value, conds in entries:
        if key == "exposed-modules":
            mods.extend((x, _cond(conds)) for x in re.split(r"[,\s]+", value) if x)
    info.pkgconfig = _unique(pc)
    info.extra_libraries = _unique(libs)
    # unconditional modules first so the stub import is the most reliable one
    unconditional = [n for n, c in mods if c is None]
    conditional = [n for n, c in mods if c is not None]
    info.exposed_modules = unconditional + conditional
    info.unconditional_modules = unconditional
    return info
