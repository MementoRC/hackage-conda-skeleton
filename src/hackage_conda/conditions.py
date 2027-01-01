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
    r"|(flag|os|arch|impl)\s*\(|(true|false)(?![\w-]))",
    re.IGNORECASE,
)
_IMPL_RE = re.compile(r"^ghc(?![\w-])\s*(.*)$", re.IGNORECASE | re.DOTALL)
_RANGE_TOKEN = re.compile(
    r"\s*(\|\||&&|\^>=|>=|<=|==|<|>|\(|\)|\{|\}|,|-any(?![\w-])|-none(?![\w-])"
    r"|\d+(?:\.\d+)*(?:\.\*)?)",
)


class CondError(ValueError):
    """Condition could not be parsed or evaluated."""


def _balanced_arg(text: str, start: int) -> tuple[str, int]:
    """Text up to the `)` closing an already-opened `(`; returns (inner, end pos)."""
    depth = 1
    for i in range(start, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return text[start:i].strip(), i + 1
    raise CondError(f"missing closing parenthesis: {text!r}")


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
            arg, pos = _balanced_arg(text, pos)
            out.append((m.group(3).lower(), arg))
        else:
            out.append(("const", m.group(4).lower() == "true"))
    return out


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(x) for x in text.split("."))


def _upper_bound(want: tuple[int, ...]) -> tuple[int, ...]:
    """Exclusive upper bound of `^>= want`: bump the second component (major)."""
    return (want[0], (want[1] if len(want) > 1 else 0) + 1)


class _RangeParser:
    """Cabal version-range grammar, evaluated against GHC_VERSION."""

    def __init__(self, text: str):
        self.text = text
        self.toks: list[str] = []
        pos = 0
        while pos < len(text.rstrip()):
            m = _RANGE_TOKEN.match(text, pos)
            if not m:
                raise CondError(f"unsupported impl constraint: {text!r}")
            self.toks.append(m.group(1))
            pos = m.end()
        self.i = 0

    def _peek(self) -> str | None:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def _next(self) -> str:
        tok = self._peek()
        if tok is None:
            raise CondError(f"unsupported impl constraint: {self.text!r}")
        self.i += 1
        return tok

    def parse(self) -> bool:
        value = self._or()
        if self.i != len(self.toks):
            raise CondError(f"unsupported impl constraint: {self.text!r}")
        return value

    def _or(self) -> bool:
        value = self._and()
        while self._peek() == "||":
            self.i += 1
            value = self._and() or value
        return value

    def _and(self) -> bool:
        value = self._prim()
        while self._peek() == "&&":
            self.i += 1
            value = self._prim() and value
        return value

    def _prim(self) -> bool:
        tok = self._next()
        if tok == "(":
            value = self._or()
            if self._next() != ")":
                raise CondError(f"unsupported impl constraint: {self.text!r}")
            return value
        if tok in ("-any", "-none"):
            return tok == "-any"
        if tok in ("==", "^>=", ">=", "<=", "<", ">"):
            return self._compare(tok)
        raise CondError(f"unsupported impl constraint: {self.text!r}")

    def _compare(self, op: str) -> bool:
        if op in ("==", "^>=") and self._peek() == "{":
            self.i += 1
            return self._version_set(op)
        return self._test(op, self._next())

    def _version_set(self, op: str) -> bool:
        result = False
        while True:
            result = self._test(op, self._next()) or result
            tok = self._next()
            if tok == "}":
                return result
            if tok != ",":
                raise CondError(f"unsupported impl constraint: {self.text!r}")

    def _test(self, op: str, ver: str) -> bool:
        have = GHC_VERSION
        if ver.endswith(".*"):
            if op != "==":
                raise CondError(f"unsupported impl constraint: {self.text!r}")
            want = _version(ver[:-2])
            return want <= have < (*want[:-1], want[-1] + 1)
        if not ver[0].isdigit():
            raise CondError(f"unsupported impl constraint: {self.text!r}")
        want = _version(ver)
        if op == "^>=":
            return want <= have < _upper_bound(want)
        return {
            ">=": have >= want,
            "<=": have <= want,
            "==": have == want,
            "<": have < want,
            ">": have > want,
        }[op]


def _impl(arg: str) -> bool:
    m = _IMPL_RE.match(arg.strip())
    if not m:
        return False  # ghcjs, hugs, ...
    rest = m.group(1).strip()
    if not rest:
        return True
    return _RangeParser(rest).parse()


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
