"""Evaluate cabal `if` conditions for a flag assignment on each target platform.

Supports flag(x), os(x), arch(x), impl(ghc [op version]), `!`/`not`, `&&`, `||`,
parentheses and true/false. Anything else raises CondError so callers can fall
back to a TODO.
"""

from __future__ import annotations

import re

GHC_VERSION = (9, 10, 3)
OSES = ("linux", "osx", "windows")
ARCHES = ("x86_64", "aarch64")

_SELECTOR_NAMES = {"linux": "linux", "osx": "osx", "windows": "win"}
_TOKEN = re.compile(
    r"\s*(?:(\|\||&&|!|\(|\))|(not)(?![\w-])"
    r"|(flag|os|arch|impl)\s*\(([^()]*)\)|(true|false)(?![\w-]))",
    re.IGNORECASE,
)
_IMPL_RE = re.compile(r"^ghc(?![\w-])\s*(.*)$", re.IGNORECASE)
_VERSION_CMP_RE = re.compile(r"^(>=|<=|==|<|>)\s*(\d+(?:\.\d+)*)$")


class CondError(ValueError):
    """Condition could not be parsed or evaluated."""


def _tokens(text: str) -> list[tuple[str, object]]:
    text = text.strip()
    out: list[tuple[str, object]] = []
    pos = 0
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m:
            raise CondError(f"cannot parse condition: {text!r}")
        pos = m.end()
        if m.group(1):
            out.append((m.group(1), None))
        elif m.group(2):
            out.append(("!", None))
        elif m.group(3):
            out.append((m.group(3).lower(), m.group(4).strip()))
        else:
            out.append(("const", m.group(5).lower() == "true"))
    return out


def _impl(arg: str) -> bool:
    m = _IMPL_RE.match(arg.strip())
    if not m:
        return False  # ghcjs, hugs, ...
    rest = m.group(1).strip()
    if not rest:
        return True
    cmp = _VERSION_CMP_RE.match(rest)
    if not cmp:
        raise CondError(f"unsupported impl constraint: {arg!r}")
    want = tuple(int(x) for x in cmp.group(2).split("."))
    have = GHC_VERSION[: len(want)] if len(want) < len(GHC_VERSION) else GHC_VERSION
    op = cmp.group(1)
    return {
        ">=": have >= want,
        "<=": have <= want,
        "==": have == want,
        "<": have < want,
        ">": have > want,
    }[op]


class _Parser:
    def __init__(
        self, toks: list[tuple[str, object]], flags: dict[str, bool], os_name: str, arch: str
    ):
        self.toks = toks
        self.flags = flags
        self.os_name = os_name
        self.arch = arch
        self.i = 0

    def _peek(self) -> str | None:
        return self.toks[self.i][0] if self.i < len(self.toks) else None

    def parse(self) -> bool:
        value = self._or()
        if self.i != len(self.toks):
            raise CondError("trailing tokens in condition")
        return value

    def _or(self) -> bool:
        value = self._and()
        while self._peek() == "||":
            self.i += 1
            rhs = self._and()
            value = value or rhs
        return value

    def _and(self) -> bool:
        value = self._not()
        while self._peek() == "&&":
            self.i += 1
            rhs = self._not()
            value = value and rhs
        return value

    def _not(self) -> bool:
        if self._peek() == "!":
            self.i += 1
            return not self._not()
        return self._atom()

    def _atom(self) -> bool:
        kind = self._peek()
        if kind is None:
            raise CondError("unexpected end of condition")
        arg = self.toks[self.i][1]
        self.i += 1
        if kind == "(":
            value = self._or()
            if self._peek() != ")":
                raise CondError("missing closing parenthesis")
            self.i += 1
            return value
        if kind == "const":
            return bool(arg)
        if kind in ("flag", "os", "arch", "impl"):
            return self._call(kind, str(arg).lower())
        raise CondError(f"unexpected token {kind!r}")

    def _call(self, kind: str, arg: str) -> bool:
        if kind == "flag":
            if arg not in self.flags:
                raise CondError(f"unknown flag {arg}")
            return self.flags[arg]
        if kind == "os":
            return (
                arg == self.os_name
                or (self.os_name == "osx" and arg == "darwin")
                or (self.os_name == "windows" and arg == "mingw32")
            )
        if kind == "arch":
            return arg == self.arch
        return _impl(arg)


def condition_oses(cond: str, flags: dict[str, bool]) -> frozenset[str]:
    """OS names (linux/osx/windows) on which `cond` holds, for ghc on x86_64 and aarch64."""
    fl = {k.lower(): v for k, v in flags.items()}
    toks = _tokens(cond)
    result: set[str] = set()
    for os_name in OSES:
        vals = {_Parser(toks, fl, os_name, arch).parse() for arch in ARCHES}
        if len(vals) > 1:
            raise CondError("condition differs by architecture")
        if vals == {True}:
            result.add(os_name)
    return frozenset(result)


def os_selector(oses: frozenset[str] | set[str]) -> str:
    """conda recipe selector for a proper subset of OSES."""
    if set(oses) == {"linux", "osx"}:
        return "unix"
    return " or ".join(_SELECTOR_NAMES[o] for o in OSES if o in oses)
