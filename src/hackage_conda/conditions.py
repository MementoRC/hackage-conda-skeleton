"""Evaluate cabal `if` conditions for a flag assignment on each target platform.

Supports flag(x), os(x), arch(x), impl(ghc [range]), `!`, `&&`, `||`,
parentheses and true/false. Anything else raises CondError so callers can fall
back to a TODO.

The impl range is a Cabal version range: comparisons (`<`, `<=`, `==`, `>=`,
`>`), wildcards (`== 9.10.*`), caret bounds (`^>= 9.10`, upper bound is the
next major as in Cabal), `-any`/`-none`, and `&&`/`||`/parentheses (nesting
capped at 50). Brace version sets are rejected, as in Cabal's condition parser.
"""

from __future__ import annotations

import itertools
import re

GHC_VERSION = (9, 10, 3)
# GHC 9.10.3 release notes, included libraries; unlisted packages are never judged unsatisfiable.
BOOT_VERSIONS = {
    "base": (4, 20, 2, 0),
    "ghc-prim": (0, 12, 0),
    "template-haskell": (2, 22, 0, 0),
}
OSES = ("linux", "osx", "windows")
ARCHES = ("x86_64", "aarch64")

_SELECTOR_NAMES = {"linux": "linux", "osx": "osx", "windows": "win"}
_OPCHARS = r"!#$%&*+/<=>?@\\^|~-"
_WS = " \t"  # Cabal whitespace: only space and tab
# Cabal keywords and boolean literals are exact (case-sensitive) tokens.
_TOKEN = re.compile(
    rf"[ \t]*(?:([{_OPCHARS}]+|\(|\))"
    r"|(flag|os|arch|impl)[ \t]*\(|(true|True|false|False)(?![\w-]))",
)
_OUTER_OPS = frozenset({"||", "&&", "!"})
# Cabal lexes the whole name token (alphanumerics and `-`) before any range, so
# `ghc-any` is one token; operator chars are a separate class (`ghc>=9.2` is fine).
_IMPL_RE = re.compile(r"^([\w-]+)[ \t]*(.*)$", re.DOTALL)
_IMPL_NAME = re.compile(r"[^\W_]+")  # a valid compiler name: isAlphaNum only
_OS_ALIASES = {"mingw32": "windows", "win32": "windows", "darwin": "osx"}
_IDENT_ARG = re.compile(r"[ \t]*([\w.-]+)[ \t]*\)")
_NUM = r"(?:0|[1-9][0-9]{0,8})"
# Cabal's condition wildcard path is lenient about leading zeros in the prefix
# (`== 09.10.*`); accepting is the safe side. Plain versions stay strict (_NUM).
_WNUM = r"[0-9]{1,9}"
_RANGE_TOKEN = re.compile(
    r"[ \t]*(\(|\)|-any(?![\w-])|-none(?![\w-])"
    rf"|[{_OPCHARS}]+"
    rf"|{_WNUM}(?:\.{_WNUM})*\.[ \t]*\*(?![{_OPCHARS}])(?![\w.])"
    rf"|{_NUM}(?:\.{_NUM})*(?:-[^\W_]+)*(?![\w.]))",
)
_RANGE_OPS = frozenset({"||", "&&", "^>=", ">=", "<=", "==", "<", ">"})
_MAX_RANGE_DEPTH = 50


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
                return text[start:i].strip(_WS), i + 1
    raise CondError(f"missing closing parenthesis: {text!r}")


def _tokens(text: str) -> list[tuple[str, object]]:
    text = text.strip(_WS)
    out: list[tuple[str, object]] = []
    pos = 0
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m:
            raise CondError(f"cannot parse condition: {text!r}")
        pos = m.end()
        if m.group(1):
            tok = m.group(1)
            if tok[0] in _OPCHARS and tok not in _OUTER_OPS:
                raise CondError(f"cannot parse condition: {text!r}")
            out.append((tok, None))
        elif m.group(2):
            kind = m.group(2)
            if kind == "impl":
                arg, pos = _balanced_arg(text, pos)
            else:
                am = _IDENT_ARG.match(text, pos)
                if not am:
                    raise CondError(f"malformed {kind}() argument: {text!r}")
                arg, pos = am.group(1), am.end()
            out.append((kind, arg))
        else:
            out.append(("const", m.group(3) in ("true", "True")))
    return out


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(x) for x in text.split("."))


def _upper_bound(want: tuple[int, ...]) -> tuple[int, ...]:
    """Exclusive upper bound of `^>= want`: bump the second component (major)."""
    return (want[0], (want[1] if len(want) > 1 else 0) + 1)


class _RangeParser:
    """Cabal version-range grammar, evaluated against GHC_VERSION."""

    def __init__(self, text: str, have: tuple[int, ...] = GHC_VERSION):
        self.text = text
        self.have = have
        self.toks: list[str] = []
        pos = 0
        depth = 0
        while pos < len(text.rstrip(_WS)):
            m = _RANGE_TOKEN.match(text, pos)
            if not m:
                raise CondError(f"unsupported impl constraint: {text!r}")
            tok = m.group(1)
            if tok[0] in _OPCHARS and tok not in _RANGE_OPS and tok not in ("-any", "-none"):
                raise CondError(f"unsupported impl constraint: {text!r}")
            depth += (tok == "(") - (tok == ")")
            if depth > _MAX_RANGE_DEPTH:
                raise CondError(f"impl constraint nested too deeply: {text[:40]!r}")
            self.toks.append(tok)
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
            return self._test(tok, self._next())
        raise CondError(f"unsupported impl constraint: {self.text!r}")

    def _test(self, op: str, ver: str) -> bool:
        have = self.have
        if not ver[0].isdigit():
            raise CondError(f"unsupported impl constraint: {self.text!r}")
        if ver.endswith("*"):
            if op != "==":
                raise CondError(f"unsupported impl constraint: {self.text!r}")
            want = _version(ver[: ver.rindex(".")])
            return want <= have < (*want[:-1], want[-1] + 1)
        want = _version(ver.split("-", 1)[0])
        if op == "^>=":
            return want <= have < _upper_bound(want)
        # Cabal orders versions lexicographically on component lists, with no zero padding
        return {
            ">=": have >= want,
            "<=": have <= want,
            "==": have == want,
            "<": have < want,
            ">": have > want,
        }[op]


_SPLIT_OPS = re.compile(r"\^>=|>=|<=|==|&&|\|\||<|>")
_VERSION_SET_RE = re.compile(r"(==|\^>=)[ \t]*\{([^{}]*)\}")
_PLAIN_VERSION = re.compile(rf"{_NUM}(?:\.{_NUM})*")


def _expand_version_sets(text: str) -> str:
    """Rewrite `== {a, b}` / `^>= {a, b}` (cabal-version >= 3.0) as `(== a || == b)`."""

    def repl(m: re.Match[str]) -> str:
        items = [i.strip(_WS) for i in m.group(2).split(",")]
        if not all(_PLAIN_VERSION.fullmatch(i) for i in items):
            raise CondError(f"unsupported version set: {text!r}")
        return "(" + " || ".join(f"{m.group(1)} {i}" for i in items) + ")"

    return _VERSION_SET_RE.sub(repl, text)


def version_in_range(constraint: str, have: tuple[int, ...], allow_sets: bool = False) -> bool:
    """Whether version `have` satisfies a Cabal version range (empty means any).

    `allow_sets` accepts `== {a, b}` and `^>= {a, b}`, valid in build-depends only.
    """
    text = constraint.strip(_WS)
    if allow_sets:
        # build-depends ranges tokenise operators one by one (`>=4.9&&<5` is valid there)
        text = _SPLIT_OPS.sub(r" \g<0> ", _expand_version_sets(text)).strip(_WS)
    return _RangeParser(text, have).parse() if text else True


def _impl(arg: str) -> bool:
    m = _IMPL_RE.match(arg.strip(_WS))
    # Cabal rejects names made only of ASCII digits.
    if not m or not _IMPL_NAME.fullmatch(m.group(1)) or re.fullmatch(r"[0-9]+", m.group(1)):
        raise CondError(f"malformed impl() argument: {arg!r}")
    rest = m.group(2).strip(_WS)
    # Cabal parses the range for every compiler name; only ghc can be true here.
    value = _RangeParser(rest).parse() if rest else True
    return value and m.group(1).lower() == "ghc"


class _Parser:
    def __init__(
        self,
        toks: list[tuple[str, object]],
        flags: dict[str, bool],
        os_name: str,
        arch: str,
        impls: dict[str, bool] | None = None,
    ):
        self.toks = toks
        self.impls = impls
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
            return self._call(kind, str(arg))
        raise CondError(f"unexpected token {kind!r}")

    def _call(self, kind: str, arg: str) -> bool:
        if kind == "impl":
            if self.impls is not None:
                _impl(arg)  # still validates the argument
                return self.impls[arg]
            return _impl(arg)
        arg = arg.lower()
        if kind == "flag":
            if arg not in self.flags:
                raise CondError(f"unknown flag {arg}")
            return self.flags[arg]
        if kind == "os":
            return _OS_ALIASES.get(arg, arg) == self.os_name
        return arg == self.arch


def condition_oses(
    cond: str,
    flags: dict[str, bool],
    impls: dict[str, bool] | None = None,
    any_arch: bool = False,
) -> frozenset[str]:
    """OS names (linux/osx/windows) on which `cond` holds, for ghc on x86_64 and aarch64.

    `impls` maps each impl() argument to an assumed truth value instead of evaluating it.
    With `any_arch` an OS counts if the condition holds on some architecture, instead of
    raising when the architectures disagree.
    """
    fl = {k.lower(): v for k, v in flags.items()}
    toks = _tokens(cond)
    result: set[str] = set()
    for os_name in OSES:
        try:
            vals = {_Parser(toks, fl, os_name, arch, impls).parse() for arch in ARCHES}
        except RecursionError as exc:
            raise CondError("condition nested too deeply") from exc
        if len(vals) > 1 and not any_arch:
            raise CondError("condition differs by architecture")
        if True in vals:
            result.add(os_name)
    return frozenset(result)


_MAX_FREE_FLAGS = 10


def condition_oses_any_flags(cond: str) -> frozenset[str]:
    """OS names on which `cond` can hold for some value of each flag and impl() it mentions.

    impl() terms are free: a patch may change them, so they never rule a condition out.
    """
    toks = _tokens(cond)
    names = sorted({str(a).lower() for k, a in toks if k == "flag"})
    impl_args = sorted({str(a) for k, a in toks if k == "impl"})
    if len(names) + len(impl_args) > _MAX_FREE_FLAGS:
        raise CondError("too many flags to enumerate")
    result: set[str] = set()
    for values in itertools.product((False, True), repeat=len(names) + len(impl_args)):
        flags = dict(zip(names, values[: len(names)], strict=True))
        impls = dict(zip(impl_args, values[len(names) :], strict=True))
        result |= condition_oses(cond, flags, impls, any_arch=True)
    return frozenset(result)


def os_selector(oses: frozenset[str] | set[str]) -> str:
    """conda recipe selector for a proper subset of OSES."""
    if set(oses) == {"linux", "osx"}:
        return "unix"
    return " or ".join(_SELECTOR_NAMES[o] for o in OSES if o in oses)
