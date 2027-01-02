import pytest

from hackage_conda.conditions import CondError, condition_oses

ALL = frozenset({"linux", "osx", "windows"})
NONE = frozenset()

# GHC_VERSION is 9.10.3
CASES = [
    ("impl(ghc)", True),
    ("impl(ghcjs >= 1)", False),
    ("impl(ghc <= 9.10)", False),
    ("impl(ghc < 9.10)", False),
    ("impl(ghc == 9.10)", False),
    ("impl(ghc > 9.10)", True),
    ("impl(ghc >= 9.10)", True),
    ("impl(ghc == 9.10.3)", True),
    ("impl(ghc <= 9.10.3)", True),
    ("impl(ghc < 9.10.3)", False),
    ("impl(ghc >= 9.10.4)", False),
    ("impl(ghc > 9.9)", True),
    ("impl(ghc <= 9.10.3.1)", True),
    ("impl(ghc==9.10.*)", True),
    ("impl(ghc == 9.10.*)", True),
    ("impl(ghc < 9.10.3.0)", True),  # 9.10.3 < 9.10.3.0: no zero padding
    ("impl(ghc >= 9.10.3.0)", False),
    ("impl(ghc == 9.10.3.0)", False),
    ("impl(ghc == 9.8.*)", False),
    ("impl(ghc == 9.*)", True),
    ("impl(ghc ^>= 9.10.1)", True),
    ("impl(ghc ^>= 9.10.4)", False),
    ("impl(ghc ^>= 9.8)", False),
    ("impl(ghc ^>= 9.10)", True),
    ("impl(ghc ^>= 9)", False),  # Cabal majorUpperBound [9] = 9.1
    ("impl(ghc ^>= 8)", False),
    ("impl(ghc ^>=9.8.1)", False),
    ("impl(ghc >= 9.2 && < 9.12)", True),
    ("impl(ghc >= 9.2 && < 9.10)", False),
    ("impl(ghc >=9.2&& <9.12)", True),
    ("impl(ghc == 9.10.3-rc1)", True),
    ("impl(ghc == 9.10.2-rc1)", False),
    ("impl(ghc >= 9.10.3-alpha-2)", True),
    ("impl(ghc == 09.10.*)", True),
    ("impl(ghc == 09.8.*)", False),
    ("impl(ghc>=9.2)", True),
    ("impl(ghc == 9.10. *)", True),
    ("impl(ghc == 9.8.  *)", False),
    ("impl(ghc <= 123456789)", True),
    ("impl(ghc < 9.0 || >= 9.10)", True),
    ("impl(ghc < 9.0 || >= 9.12)", False),
    ("impl(ghc < 9.0 || >= 9.2 && < 9.4)", False),
    ("impl(ghc >= 9.0 || < 9.0 && < 1)", True),
    ("impl(ghc (< 9.0 || >= 9.2) && < 9.12)", True),
    ("impl(ghc (< 9.0 || >= 9.2) && < 9.10)", False),
    ("impl(ghc ((>= 9.10)))", True),
    ("impl(ghc -any)", True),
    ("impl(ghc -none)", False),
    ("impl(ghc == 9.10.* || == 9.8.*)", True),
]


@pytest.mark.parametrize(("cond", "expected"), CASES)
def test_impl_ranges(cond, expected):
    assert condition_oses(cond, {}) == (ALL if expected else NONE)


def test_impl_nested_in_outer_condition():
    flags = {"x": True, "y": False}
    assert condition_oses("flag(x) && impl(ghc >= 9.2 && < 9.12)", flags) == ALL
    assert condition_oses("flag(x) && impl(ghc >= 9.2 && < 9.10)", flags) == NONE
    assert condition_oses("flag(y) || impl(ghc < 9.0 || >= 9.10)", flags) == ALL
    assert condition_oses("!impl(ghc == 9.10) && (flag(x))", flags) == ALL
    assert condition_oses("os(windows) && impl(ghc (>= 9.2 || < 1))", flags) == {"windows"}


@pytest.mark.parametrize(
    ("cond", "expected"),
    [
        ("flag(x) && !flag(y)", ALL),
        ("flag(y) || (!flag(x)) || flag(x)", ALL),
        ("!flag(y)", ALL),
        ("! flag(y)", ALL),
        ("!\tflag(y)", ALL),
        ("\tflag(x) \t&&\t flag(x) ", ALL),
        ("impl(ghcjs >= 0.2)", NONE),
        ("impl(ghcjs)", NONE),
        ("impl(ghc\t>=\t9.2)", ALL),
        ("impl(GHC >= 9.2)", ALL),
        ("impl(gh\u00e9c >= 1)", NONE),
        ("impl(ghc == 9.10.3-caf\u00e9)", ALL),
        ("impl(ghc == 9.10.3-CAF\u00c9-x1)", ALL),
        ("os(win32)", {"windows"}),
        ("os(Windows)", {"windows"}),
        ("os(MinGW32)", {"windows"}),
        ("os(darwin)", {"osx"}),
        ("os(Darwin) || os(LINUX)", {"osx", "linux"}),
        ("os(cygwin32)", NONE),
        ("os(freebsd)", NONE),
        ("arch(X86_64) || arch(AARCH64)", ALL),
        ("arch(amd64) || arch(arm64)", NONE),
        ("True && !False", ALL),
        ("false || true", ALL),
        ("flag(X)", ALL),
        ("impl(ghcjs == 9.10.3)", NONE),
    ],
)
def test_operators_and_whitespace_ok(cond, expected):
    assert condition_oses(cond, {"x": True, "y": False}) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "impl(ghc >=)",
        "impl(ghc foo)",
        "impl(ghc >= 9.2 &&)",
        "impl(ghc || >= 9.2)",
        "impl(ghc >= 9.2 < 9.4)",
        "impl(ghc (>= 9.2)",
        "impl(ghc >= 9.2))",
        "impl(ghc == { 9.8, 9.10.3 })",
        "impl(ghc ^>= { 9.8, 9.10.1 })",
        "impl(ghc >=9.2&&<9.12)",
        "impl(ghc >= 09.2)",
        "impl(ghc >= 9.02)",
        "impl(ghc >= 1234567890)",
        "impl(ghc >= \u0669.2)",
        "impl(ghc == 9.10.3-)",
        "os(linux(foo))",
        "flag(a(b))",
        "arch(x86_64 ())",
        "os()",
        "impl(ghc " + "(" * 400 + ">= 9.2" + ")" * 400 + ")",
        "impl(ghc >= 9.*)",
        "impl(ghc ^>= 9.10.*)",
        "impl(ghc >= 9..2)",
        "impl(ghcjs (>=))",
        "impl(ghcjs >= )",
        "impl(>=)",
        "os(linux)&&!os(osx)",
        "os(linux)||!os(osx)",
        "!!os(linux)",
        "os(linux) &&& os(osx)",
        "os(linux) |&| os(osx)",
        "os(linux) && \u001cos(osx)",
        "os(linux)\u001c",
        "os(linux) &&\nos(osx)",
        "os(linux)\r&& os(osx)",
        "os(linux)\u00a0&& os(osx)",
        "impl(ghc >= 9.2\u001c)",
        "impl(ghc\n>= 9.2)",
        "impl(ghc >= 9.2\n&& < 9.12)",
        "impl(ghc >= 9.2\r)",
        "OS(linux)",
        "Flag(x)",
        "ARCH(x86_64)",
        "Impl(ghc)",
        "TRUE",
        "False2",
        "not false",
        "not (os(linux))",
        "impl(ghc -ANY)",
        "impl(ghc -None)",
        "impl(123)",
        "impl(ghc_x)",
        "impl(ghc == 9.10.3-caf_e)",
        "impl(ghc-any)",
        "impl(ghc-9.10)",
        "impl(ghc == \u0669.10.*)",
        "impl(ghc >= 09.10)",
    ],
)
def test_impl_malformed_raises(bad):
    with pytest.raises(CondError):
        condition_oses(bad, {})
