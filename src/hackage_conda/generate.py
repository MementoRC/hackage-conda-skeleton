"""Render a haskell-<name> conda-forge v1 recipe from parsed cabal data."""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import shlex
import textwrap
import unicodedata
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from . import mapping
from .cabal import CabalInfo, Dep, is_c_lib_flag, parse_cabal
from .conditions import OSES, CondError, condition_oses, condition_oses_any_flags, os_selector
from .hackage import Hackage

GHC_VERSION = "9.10.3"
TEMPLATE_DIR = Path(__file__).parent / "templates"
PLACEHOLDER_SHA = "0" * 64
SHA_TODO = "  # TODO: fill in sha256"

_PLAIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _./(),+-]*$")
_URL_RE = re.compile(r"^https?://[^\s#]+$")


def yq(value: str) -> str:
    """YAML scalar: plain when obviously safe, else double-quoted."""
    if (_PLAIN_RE.match(value) or _URL_RE.match(value)) and not value.endswith(" "):
        return value
    return json.dumps(value)


def _env() -> Environment:
    # custom delimiters so recipe `${{ }}` and bash `${...}` pass through untouched
    env = Environment(  # nosec B701 - generating YAML/shell, not HTML
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        variable_start_string="<<",
        variable_end_string=">>",
        comment_start_string="<#",
        comment_end_string="#>",
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
        undefined=StrictUndefined,
        autoescape=False,
    )
    env.filters["yq"] = yq
    env.filters["sh"] = shlex.quote
    return env


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


def join_and(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _sq(text: str) -> str:
    return text.replace("'", "'\\''")


def dep_var(name: str) -> str:
    return name.replace("-", "_") + "_version"


def dep_oses(dep: Dep, flags: dict[str, bool]) -> frozenset[str] | None:
    """OSes a dep applies to; None when its condition cannot be evaluated."""
    if dep.condition is None:
        return frozenset(OSES)
    try:
        return condition_oses(dep.condition, flags)
    except CondError:
        return None


def hs_dependencies(
    info: CabalInfo, ov: dict, boot: set[str] | None = None, flags: dict[str, bool] | None = None
) -> list[Dep]:
    """Non-boot haskell dependencies, i.e. the ones that become haskell-<dep> packages.

    With `flags`, deps whose condition is false on every platform are left out.
    """
    boot = mapping.load_boot_packages() if boot is None else boot
    drop = {d.lower() for d in ov.get("drop_deps", [])}
    deps = [d for d in info.deps if d.name.lower() not in boot and d.name.lower() not in drop]
    if flags is not None:
        deps = [d for d in deps if dep_oses(d, flags) != frozenset()]
    return deps


def select_deps(
    info: CabalInfo, ov: dict, boot: set[str] | None, flag_vals: dict[str, bool]
) -> list[Dep]:
    """The haskell deps a recipe renders; shared by version lookup and rendering.

    Patches may change flag defaults and flag conditions, so with patches flags count as unknown:
    a dep is left out only if os()/arch() make its condition false on every platform for every
    flag value. impl() is not judged either, since a patch may change it.
    """
    if not ov.get("patches"):
        return hs_dependencies(info, ov, boot, flag_vals)
    return [d for d in hs_dependencies(info, ov, boot) if _possible_anywhere(d)]


def _oses_any_flags(dep: Dep) -> frozenset[str] | None:
    """OSes a dep can apply to with flags and impl() free; None when unevaluable."""
    if dep.condition is None:
        return frozenset(OSES)
    try:
        return condition_oses_any_flags(dep.condition)
    except CondError:
        return None


def _possible_anywhere(dep: Dep) -> bool:
    return _oses_any_flags(dep) != frozenset()


_CONDA_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_.-]*")


_TODO_MARKER = "!todo:"
# platform class of a build_tools.yaml mapping -> the OSes it covers
_CLASS_OSES = {
    "unix": frozenset({"linux", "osx"}),
    "non-unix": frozenset({"windows"}),
    "osx": frozenset({"osx"}),
    "linux": frozenset({"linux"}),
}


def _tool_variants(entry: mapping.ToolEntry) -> list[tuple[frozenset[str] | None, str | None]]:
    """(OSes the value applies to or None for all, conda name / todo marker / None)."""
    if isinstance(entry, dict):
        return [(_CLASS_OSES[cls], val) for cls, val in entry.items()]
    return [(None, entry)]


def _add_todo(todos: list[str], text: str) -> None:
    if text not in todos:
        todos.append(text)


def _emit_tool(
    out: list[dict[str, str]],
    seen: set[tuple[str, str]],
    pins: dict[str, str],
    name: str,
    key: str,
    conda: str,
    selector: str,
    pinned: dict[str, str],
) -> None:
    if conda.startswith("${{"):  # compiler-mapped: a version pin has nothing to attach to
        if key in pinned:
            raise ValueError(
                f"dep_versions pin for build tool {name} is invalid: it maps to {conda}"
            )
        pin = ""
    else:
        # aliases of one conda package share its pin: resolve before dedup drops an entry
        pin = pinned.get(key) or pinned.get(conda.lower()) or ""
    if pin and pins.setdefault(conda, pin) != pin:
        raise ValueError(
            f"conflicting dep_versions pins for build tool {conda}: {pins[conda]} vs {pin}"
        )
    if (conda, selector) not in seen:
        seen.add((conda, selector))
        out.append(
            {
                "name": conda,
                "sel": selector,
                "guard": sel_guard(selector),
                "version": "",
                "var": "tool_" + re.sub(r"\W", "_", conda) + "_version",
            }
        )


def build_tool_deps(
    info: CabalInfo,
    ov: dict,
    boot: set[str],
    flag_vals: dict[str, bool],
    tools: dict[str, mapping.ToolEntry] | None = None,
) -> tuple[list[dict[str, str]], list[str]]:
    """Build requirements for the package's build tools, as ({name, sel, guard}, todo comments).

    Tools map through data/build_tools.yaml (None: ships with ghc, nothing emitted). Unmapped
    tools become `haskell-<name>` (the library convention) plus a TODO to verify it. Selector
    and condition handling mirror the haskell deps.
    """
    tools = mapping.load_build_tools() if tools is None else tools
    patched = bool(ov.get("patches"))
    drop = {d.lower() for d in ov.get("drop_tools", [])}
    pinned = {k.lower(): v for k, v in ov.get("dep_versions", {}).items()}
    out: list[dict[str, str]] = []
    todos: list[str] = []
    seen: set[tuple[str, str]] = set()
    pins: dict[str, str] = {}
    for t in info.build_tools:
        key = t.name.lower()
        # the tool map comes first: a mapped tool is an executable package, never a boot library
        # (legacy `build-tools: cabal` must not vanish into the Cabal boot library)
        if key in drop:
            continue
        if key in tools and tools[key] is None:
            if key in pinned:
                raise ValueError(
                    f"dep_versions pin for build tool {t.name} is invalid: it needs no package"
                )
            continue
        if key not in tools and key in boot:
            continue
        if key in tools:
            variants = _tool_variants(tools[key])
        else:
            conda = f"haskell-{key}"
            if not _CONDA_NAME_RE.fullmatch(conda):
                todos.append(f"TODO: map build tool {t.name}")
                continue
            variants = [(None, conda)]
        oses = _oses_any_flags(t) if patched else dep_oses(t, flag_vals)
        if oses == frozenset():
            continue
        if oses is None:
            _add_todo(todos, f"TODO: conditional build tool {t.name} (if {t.condition}); check it")
        if key not in tools:
            _add_todo(todos, f"TODO: verify build tool {t.name} is packaged as {variants[0][1]}")
        for cls_oses, value in variants:
            if value is None:
                continue
            # the tool's own condition and the platform class combine as an OS set intersection
            eff = cls_oses if oses is None else oses if cls_oses is None else oses & cls_oses
            if eff == frozenset():
                continue
            selector = "" if eff is None or eff == frozenset(OSES) else os_selector(eff)
            if value.startswith(_TODO_MARKER):
                where = f" ({selector})" if selector else ""
                _add_todo(todos, f"TODO: {value[len(_TODO_MARKER) :].strip()}{where}")
                continue
            _emit_tool(out, seen, pins, t.name, key, value, selector, pinned)
    for entry in out:
        entry["version"] = pins.get(entry["name"], "")
    return out, todos


_FLAG_OPTION_RE = re.compile(r"(?:--flags=|-f)(.*)", re.DOTALL)
_FLAG_TOKEN_RE = re.compile(r"([+-]?)([A-Za-z0-9_][A-Za-z0-9_-]*)")
_HTTP_GITHUB_RE = re.compile(r"^http://((?:www\.)?github\.com)")


def https_github(url: str) -> str:
    return _HTTP_GITHUB_RE.sub(r"https://\1", url)


def resolve_flags(info: CabalInfo, ov: dict, c_libs: dict) -> dict[str, bool]:
    """Cabal defaults, then the system-C-lib rule, then override flags."""
    vals = {f.name: f.default for f in info.flags}
    mapped = any(c_libs.get(lib) for lib in info.pkgconfig + info.extra_libraries)
    if "pkg-config" in vals and mapped:
        for name in vals:
            if is_c_lib_flag(name):
                vals[name] = name == "pkg-config"
    for name, enabled in parse_flag_overrides(ov.get("flags", [])):
        if name in vals:
            vals[name] = enabled
    return vals


def parse_flag_overrides(raw_args: list) -> list[tuple[str, bool]]:
    """Parse `-f`/`--flags=` override strings (single or space-grouped) into (name, enabled) pairs."""
    out: list[tuple[str, bool]] = []
    for raw in raw_args:
        if not isinstance(raw, str):
            raise ValueError(f"invalid cabal flag argument {raw!r}: expected a string")
        m = _FLAG_OPTION_RE.match(raw.strip())
        if not m:
            raise ValueError(
                f"invalid cabal flag argument {raw!r}: expected -f FLAGS or --flags=FLAGS"
            )
        body = m.group(1).strip()
        if len(body) >= 2 and body[0] == body[-1] and body[0] in "\"'":
            body = body[1:-1]
        tokens = body.split()
        if not tokens:
            raise ValueError(f"invalid cabal flag argument {raw!r}: no flag names given")
        for tok in tokens:
            tm = _FLAG_TOKEN_RE.fullmatch(tok)
            if not tm:
                raise ValueError(
                    f"invalid cabal flag token {tok!r} in {raw!r}: expected NAME with an optional + or - prefix"
                )
            out.append((tm.group(2).lower(), tm.group(1) != "-"))
    return out


def flag_args(info: CabalInfo, ov: dict, vals: dict[str, bool]) -> list[tuple[str, bool]]:
    """Effective assignments, sorted by name: every declared flag (automatic and manual) pinned to
    its resolved value, plus overrides naming flags the cabal file does not declare."""
    overrides = dict(parse_flag_overrides(ov.get("flags", [])))
    known = {f.name for f in info.flags}
    out = {f.name: vals[f.name] for f in info.flags}
    out.update((n, on) for n, on in overrides.items() if n not in known)
    return sorted(out.items())


# Cabal grammar: components of alphanumerics, each with at least one letter, joined by single hyphens.
_PKG_NAME_RE = re.compile(r"[A-Za-z0-9]*[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]*[A-Za-z][A-Za-z0-9]*)*")
_VERSION_RE = re.compile(r"[0-9]+(?:\.[0-9]+)*")


def validate_identifiers(name: str, version: str) -> None:
    """Reject package names and versions outside the Cabal grammar; they end up in shell commands."""
    if not _PKG_NAME_RE.fullmatch(name):
        raise ValueError(
            f"invalid cabal package name {name!r}: expected hyphen-separated alphanumeric words, each with a letter"
        )
    if not _VERSION_RE.fullmatch(version):
        raise ValueError(f"invalid package version {version!r}: expected digits and dots")


def shell_flag_args(assignments: list[tuple[str, bool]]) -> list[str]:
    """Render assignments as canonical `-f NAME` / `-f-NAME`, shell-quoted."""
    return [f"-f {shlex.quote(n)}" if on else f"-f-{shlex.quote(n)}" for n, on in assignments]


def _ref_parts(path: str) -> list[str]:
    """Case-folded components of a normalised relative path; [] for empty or `.`."""
    # syntactic double quotes are removed at parse time (cabal._paths); characters here are literal
    p = path.replace("\\", "/")
    if not p:
        return []
    p = posixpath.normpath(p)
    return [] if p == "." else p.casefold().split("/")


def _raw_ref_parts(path: str) -> list[str]:
    """Case-folded components without resolving `..`; empty and `.` components dropped."""
    return [c for c in path.replace("\\", "/").casefold().split("/") if c not in ("", ".")]


def _parts_under(parts: list[str], dparts: list[str]) -> bool:
    return len(parts) >= len(dparts) and all(
        a == b or any(c in a for c in "*?[{") for a, b in zip(parts, dparts, strict=False)
    )


def _path_refs_dir(path: str, dparts: list[str]) -> bool:
    """Field value token referencing `d`: as text, or as a path judged on the normalised and on
    the raw components (wildcard components may match any name)."""
    return (
        _text_refs_dir(path, dparts)
        or _parts_under(_ref_parts(path), dparts)
        or _parts_under(_raw_ref_parts(path), dparts)
    )


_REF_SEPS = "\\s,:;=\"'(/@"
_SEP_END_RE = re.compile(rf"[{_REF_SEPS}]$")
_FLAG_PREFIX_RE = re.compile(rf"(?:^|[{_REF_SEPS}])(?:-[a-z]+)+$", re.IGNORECASE)


def _text_refs_dir(text: str, dparts: list[str]) -> bool:
    """`d` occurs in the text after start, a separator or a glued option flag (`-Izlib`, but not
    the library flag `-lzlib`; `@zlib` response files count), and before `/`, a separator or the
    end; case-insensitive."""
    t = text.replace("\\", "/")
    pattern = re.escape("/".join(dparts)) + rf"(?=[{_REF_SEPS}]|$)"
    for m in re.finditer(pattern, t, re.IGNORECASE):
        before = t[: m.start()]
        if not before or _SEP_END_RE.search(before):
            return True
        flag = _FLAG_PREFIX_RE.search(before)
        if flag and not flag.group(0).endswith("-l"):
            return True
    return False


def dir_still_referenced(info: CabalInfo, d: str, flags: dict[str, bool]) -> bool:
    """True if an active component may still use a path under vendored dir `d`.

    Over-keeping is safe: only a reference whose condition is false on every platform with the
    resolved flags is ignored; unevaluable conditions count as references. Every field value of
    an active block is scanned (source_refs tokens). `d` (case-folded, backslashes as `/`) counts
    as referenced when it follows start, a separator (whitespace , : ; = " ' ( / @) or a glued
    option flag (`-Izlib`) and precedes `/`, a separator or the end. Separately the token and
    `d` are normalised (`./`, `//`, `..`) or taken raw and compared as path prefixes on
    component boundaries, literally and case-folded; a glob-looking component may match any
    directory name, so it counts as a reference.
    """
    dparts = _ref_parts(d)
    if not dparts:
        return False
    for path, cond in info.source_refs:
        if not _path_refs_dir(path, dparts):
            continue
        if cond is not None:
            try:
                if condition_oses(cond, flags) == frozenset():
                    continue
            except CondError:
                pass
        return True
    return False


def vendored_system_libs(
    info: CabalInfo,
    c_libs: dict,
    vendored: dict[str, list[str]],
    flags: dict[str, bool],
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """(rename, kept): (conda package, dir) for vendored dirs that bundle a C lib we take from
    conda instead; `kept` are those an active component still references, so stay in place."""
    out: list[tuple[str, str]] = []
    kept: list[tuple[str, str]] = []
    for lib in info.pkgconfig + info.extra_libraries:
        pkg = c_libs.get(lib)
        if not pkg:
            continue
        for d in vendored:
            named = pkg.lower() in d.lower() or (len(lib) > 2 and lib.lower() in d.lower())
            bundled_src = any(
                path.startswith(d + "/") and cond and "bundled" in cond
                for path, cond in info.c_sources
            )
            if not (named or bundled_src) or (pkg, d) in out or (pkg, d) in kept:
                continue
            if dir_still_referenced(info, d, flags):
                kept.append((pkg, d))
            else:
                out.append((pkg, d))
    return out, kept


def _first_per_dir(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """(package, dir) pairs keeping the first per dir, so each dir is renamed once."""
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for pkg, d in pairs:
        if d not in seen:
            seen.add(d)
            out.append((pkg, d))
    return out


def _map_c_libs(info: CabalInfo, c_libs: dict) -> tuple[list[str], list[str]]:
    mapped: list[str] = []
    unknown: list[str] = []
    for lib in info.pkgconfig + info.extra_libraries:
        if lib in c_libs:
            pkg = c_libs[lib]
            if pkg and pkg not in mapped:
                mapped.append(pkg)
        elif lib not in unknown:
            unknown.append(lib)
    return mapped, unknown


_SEL_TESTS = {
    "unix": '"${IS_UNIX}" == 1',
    "win": '"${IS_UNIX}" != 1',
    "osx": '"$(uname)" == Darwin',
    "linux": '"$(uname)" == Linux',
}


def sel_guard(sel: str) -> str:
    """bash condition for a conda selector (atoms joined by `or`); "" if empty or unmappable."""
    atoms = [a.strip() for a in sel.split(" or ")] if sel else []
    if not atoms or any(a not in _SEL_TESTS for a in atoms):
        return ""
    return "[[ " + " || ".join(_SEL_TESTS[a] for a in atoms) + " ]]"


def stub_modules(info: CabalInfo) -> list[str]:
    """Unconditional exposed modules without an `Internal` path component.

    Empty when none: Main.hs then relies on the implicit Prelude import.
    """
    return [m for m in info.unconditional_modules if "Internal" not in m.split(".")]


_HADDOCK_SUBS = [
    (re.compile(r"<[^<>|\s]+://[^<>|\s]*\|([^<>]+)>"), r"\1"),  # <url|text>
    (re.compile(r"<([^<>|\s]+://[^<>|\s]*)>"), r"\1"),  # <url>
    (re.compile(r"(?<![\w@])@([^@\s](?:[^@]*[^@\s])?)@(?![\w@])"), r"\1"),  # @code@
    (re.compile(r'"([A-Z]\w*(?:\.[A-Z]\w*)*)"'), r"\1"),  # "Module.Name"
    (re.compile(r"(?<![\w'])'([A-Za-z_][\w.']*)'(?!\w)"), r"\1"),  # 'identifier'
]


def strip_haddock(text: str) -> str:
    """Remove simple haddock markup, keeping the visible text."""
    for pat, repl in _HADDOCK_SUBS:
        text = pat.sub(repl, text)
    return text


def _description_lines(info: CabalInfo, ov: dict) -> list[str]:
    if "description" in ov:
        return [ln for ln in ov["description"].splitlines() if ln.strip()]
    text = strip_haddock(_ascii(info.description)).strip()
    text = re.sub(r"\s+\.$", ".", text)  # upstream typo "framework ."
    if not text:
        return [f"TODO: describe {info.name}"]
    return textwrap.wrap(text, width=72)


def render_package(
    info: CabalInfo,
    version: str,
    sha256: str,
    revision: int | None,
    rev_sha256: str,
    ov: dict,
    dep_versions: dict[str, str] | None = None,
    placeholder_hashes: bool = False,
    boot: set[str] | None = None,
    c_libs: dict | None = None,
    vendored: dict[str, list[str]] | None = None,
) -> dict[str, str]:
    """Return {relative path: file text} for one recipe directory."""
    boot = mapping.load_boot_packages() if boot is None else boot
    c_libs = mapping.load_c_libs() if c_libs is None else c_libs
    dep_versions = dep_versions or {}
    vendored = vendored or {}
    flag_vals = resolve_flags(info, ov, c_libs)
    if ov.get("patches") and info.pruned:
        raise ValueError(
            "patches are present but the cabal info was parsed with pruning, so unused "
            "components lack their deps; parse with prune=False (see generate_offline)"
        )
    # Pruning happened in parse_cabal with the overrides it was given. Rendering with a
    # different effective value (override, or the C-lib rule) for a flag that pruned a
    # component would silently lack that component's deps, so refuse instead of re-parsing.
    for fname, enabled in info.pruned_flags.items():
        if flag_vals.get(fname, enabled) != enabled:
            raise ValueError(
                f"flag {fname}={flag_vals[fname]} differs from the value used when parsing; "
                "pass the same overrides to parse_cabal"
            )
    hs_name = info.name
    validate_identifiers(hs_name, version)
    under = hs_name.replace("-", "_")
    test_file = f"test_{under}.sh"
    test = ov.get("test", {})

    pinned = ov.get("dep_versions", {})
    patched = bool(ov.get("patches"))  # patches may change the .cabal: keep every conditional dep
    kept = select_deps(info, ov, boot, flag_vals)
    dropped = [d.name for d in hs_dependencies(info, ov, boot) if d not in kept]
    hs_deps = []
    todo_comments = []
    for d in kept:
        # patched: the same free-flags/free-impl() OS evaluation that selected the dep
        oses = _oses_any_flags(d) if patched else dep_oses(d, flag_vals)
        # selectors stay even when patched: emitting OS-specific deps everywhere would be
        # unsolvable, so patches that change os() conditions need explicit overrides
        selector = ""
        if oses is None:
            todo_comments.append(
                f"TODO: conditional dep {d.name} (if {d.condition}); check whether it applies"
            )
        elif oses != frozenset(OSES):
            selector = os_selector(oses)
        hs_deps.append(
            {
                "name": d.name.lower(),
                "var": dep_var(d.name.lower()),
                "version": pinned.get(d.name, dep_versions.get(d.name, "TODO")),
                "sel": selector,
                "guard": sel_guard(selector),
            }
        )
    dropped_comment = (
        f"conditional dep {', '.join(dropped)} dropped: condition false on all platforms "
        + ("for any flag values" if patched else "with the resolved flags")
        if dropped
        else ""
    )
    flags = shell_flag_args(flag_args(info, ov, flag_vals))
    flags_comment = ov.get("flags_comment", "")
    if flags and "flags" not in ov and not flags_comment:
        flags_comment = "cabal flags pinned explicitly so the solver cannot change them"
    # every flag is pinned in build.sh, so all resolved values are fixed
    fixed_flags = dict(flag_vals)
    vendored_libs, kept_libs = vendored_system_libs(info, c_libs, vendored, fixed_flags)
    if patched:
        vendored_libs = []  # patches may make the vendored dirs necessary: never rename them
    # dir names come from the tarball: quote them for the shell, end option parsing with `--`
    pre_build = [
        f"# vendored C {pkg} must not be used; rename so any accidental use fails\n"
        f"mv -- {shlex.quote(d)} {shlex.quote(d + '.unused')}"
        for pkg, d in _first_per_dir(vendored_libs)
    ]
    pre_build += [
        f"# vendored {d.encode('unicode_escape').decode('ascii')}/ kept: a component still references paths under it"
        for _, d in kept_libs
    ]
    auto_pre_build = "\n".join(pre_build)
    vendored_comment = ""
    if vendored:
        # escape control characters (newlines) so a path cannot end the comment line
        paths = [p.encode("unicode_escape").decode("ascii") for ps in vendored.values() for p in ps]
        vendored_comment = (
            "TODO: vendored C code, review license_file and the license expression: "
            + ", ".join(paths)
        )
    boot_used = sorted({d.name for d in info.deps if d.name.lower() in boot}, key=str.lower)
    c_deps, unknown_c = _map_c_libs(info, c_libs)
    todo_comments += [f"TODO: map C dep {x}" for x in unknown_c]
    build_tools, tool_todos = build_tool_deps(info, ov, boot, flag_vals)
    var_owners: dict[str, str] = {d["var"]: f"haskell-{d['name']}" for d in hs_deps}
    for t in build_tools:
        if var_owners.setdefault(t["var"], t["name"]) != t["name"]:
            raise ValueError(
                f"recipe context key {t['var']} is used by both {var_owners[t['var']]} "
                f"and build tool {t['name']}"
            )
    boot_comment = ""
    if boot_used and not c_deps and not unknown_c:
        verb = "is a ghc boot package" if len(boot_used) == 1 else "are ghc boot packages"
        boot_comment = f"{join_and(boot_used)} {verb}, no C library to link"

    names = [f"haskell-{d['name']}" for d in hs_deps]
    if len(names) == 1:
        dep_comment_head = f"{names[0]} (host dep) registered its conf here;"
    else:
        dep_comment_head = f"{join_and(names)} (host deps) registered their confs here;"

    stub_line = f"{hs_name}: import ok"
    expected = list(test.get("expected_output", [stub_line]))
    if "check_body" in test:
        check_lines = ["  " + ln for ln in test["check_body"]]
    else:
        check_lines = [f"  grep -qx '{_sq(ln)}' \"$1\"" for ln in expected]
        check_lines.append(f'  [[ "$(wc -l < "$1")" -eq {len(expected)} ]]')
    packages = test.get("packages", [hs_name])
    module = info.exposed_modules[0] if info.exposed_modules else "Prelude"

    ctx = {
        "pkg_name": f"haskell-{hs_name.lower()}",
        "hs_name": hs_name,
        "cabal_file": f"{hs_name}.cabal",
        "version": version,
        "ghc_version": GHC_VERSION,
        "sha256": PLACEHOLDER_SHA if placeholder_hashes else sha256,
        "rev_sha256": PLACEHOLDER_SHA if placeholder_hashes else rev_sha256,
        "sha_todo": SHA_TODO if placeholder_hashes else "",
        "cabal_revision": "unknown" if revision is None else revision,
        "patches": ov.get("patches", []),
        "skip_non_unix": bool(ov.get("skip_non_unix", False)),
        "hs_deps": hs_deps,
        "build_tools": build_tools,
        "tool_versions": list({t["var"]: t for t in build_tools if t["version"]}.values()),
        "tool_todos": tool_todos,
        "c_deps": c_deps,
        "extra_host": ov.get("extra_host", []),
        "extra_run": ov.get("extra_run", []),
        "pkgconf": bool(info.pkgconfig) or bool(ov.get("pkgconf", False)),
        "boot_comment": boot_comment,
        "todo_comments": todo_comments,
        "dep_comment_head": dep_comment_head,
        "flags": flags,
        "dropped_comment": dropped_comment,
        "vendored_comment": vendored_comment,
        "flags_comment": flags_comment,
        "unused_sublibs": [
            {"name": s.name, "needs": ", ".join(d.name for d in s.deps) or "nothing"}
            for s in info.sublibraries
            if not s.used and not patched  # patches may need any sublibrary: strip none
        ],
        "pre_build": ov.get("pre_build", "").rstrip("\n") or auto_pre_build,
        "test_file": test_file,
        "holds": join_and([hs_name] + [d["name"] for d in hs_deps]),
        "check_lines": check_lines,
        "pkg_flags": " ".join(f"-package {p}" for p in packages),
        "module": module,
        "modules": stub_modules(info),
        "stub_line": stub_line,
        "homepage": https_github(
            ov.get("homepage") or info.homepage or f"https://hackage.haskell.org/package/{hs_name}"
        ),
        "repository": https_github(
            ov.get("repository")
            or info.repository
            or info.homepage
            or f"https://hackage.haskell.org/package/{hs_name}"
        ),
        "license": ov.get("license") or info.license or "TODO",
        "license_files": ov.get("license_file") or info.license_files or ["LICENSE"],
        "summary": _ascii(ov.get("summary") or info.synopsis or "TODO"),
        "description_lines": _description_lines(info, ov),
        "maintainers": ov.get("maintainers", ["MementoRC"]),
    }

    env = _env()
    main_hs = test.get("main_hs")
    if main_hs is None:
        main_hs = env.get_template("Main.hs.j2").render(ctx)
    elif not main_hs.endswith("\n"):
        main_hs += "\n"
    return {
        "recipe.yaml": env.get_template("recipe.yaml.j2").render(ctx),
        "build.sh": env.get_template("build.sh.j2").render(ctx),
        f"testing/{test_file}": env.get_template("test.sh.j2").render(ctx),
        "testing/Main.hs": main_hs,
    }


def _parse_for_overrides(cabal_text: str, ov: dict) -> CabalInfo:
    """Parse with the override flags. Patches may rewrite the .cabal file Setup reads and their
    content is not known here, so any patch disables component pruning (flags stay pinned)."""
    return parse_cabal(
        cabal_text,
        parse_flag_overrides(ov.get("flags", [])),
        prune=not ov.get("patches"),
        c_libs=mapping.load_c_libs(),
    )


def _resolve_dep_versions(info: CabalInfo, ov: dict, hackage: Hackage) -> dict[str, str]:
    out: dict[str, str] = {}
    flags = resolve_flags(info, ov, mapping.load_c_libs())
    for d in select_deps(info, ov, None, flags):
        if d.name in ov.get("dep_versions", {}):
            continue
        try:
            out[d.name] = hackage.latest_version(d.name)
        except (OSError, ValueError):
            continue  # left as TODO in the recipe
    return out


def generate_from_hackage(
    name: str, version: str | None, hackage: Hackage, ov: dict
) -> tuple[CabalInfo, dict[str, str]]:
    version = version or hackage.latest_version(name)
    cabal_text = hackage.cabal_text(name, version)
    info = _parse_for_overrides(cabal_text, ov)
    if not info.name:
        info.name = name
    sha256, vendored = hackage.tarball_sha256_and_vendored(name, version)
    # revision number is only a recipe comment: a failed lookup must not abort generation
    try:
        revision: int | None = hackage.latest_revision(name, version)
    except (OSError, ValueError):
        revision = None
    # hash the exact text parsed above so metadata and recipe hash cannot straddle a revision
    rev_sha = hashlib.sha256(cabal_text.encode("utf-8")).hexdigest()
    dep_versions = _resolve_dep_versions(info, ov, hackage)
    files = render_package(
        info, version, sha256, revision, rev_sha, ov, dep_versions, vendored=vendored
    )
    return info, files


def generate_offline(
    cabal_text: str, version: str | None, ov: dict
) -> tuple[CabalInfo, dict[str, str]]:
    info = _parse_for_overrides(cabal_text, ov)
    version = version or info.version
    files = render_package(
        info, version, PLACEHOLDER_SHA, None, PLACEHOLDER_SHA, ov, placeholder_hashes=True
    )
    return info, files


def write_files(outdir: str | Path, pkg_name: str, files: dict[str, str]) -> Path:
    root = Path(outdir) / pkg_name
    # stage every file first, then swap into place, so a failure leaves no mixed old/new set
    staged: list[tuple[Path, Path]] = []
    try:
        for rel, text in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_bytes(text.encode("utf-8"))
            staged.append((tmp, path))
        for tmp, path in staged:
            tmp.replace(path)
    finally:
        for tmp, _ in staged:
            tmp.unlink(missing_ok=True)
    return root
