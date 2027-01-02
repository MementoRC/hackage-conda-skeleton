import pytest

from hackage_conda.cabal import parse_cabal
from hackage_conda.conditions import CondError, version_in_range
from hackage_conda.generate import render_package, resolve_flags

C_LIBS = {"z": "zlib"}
BASE = (4, 20, 2, 0)


def _flags(info):
    return {f.name: f.default for f in info.flags}


_CLIB_HEAD = (
    "name: n\nversion: 1\n\nflag pkg-config\n  default: False\n\nflag new\n  default: True\n\n"
    "library\n  build-depends: base\n  if flag(new) && flag(pkg-config)\n"
    "    build-depends: base >= 5\n"
)


def test_c_lib_only_in_unused_sublibrary_does_not_activate_rule():
    text = _CLIB_HEAD + "\nlibrary extra\n  extra-libraries: z\n"
    info = parse_cabal(text, c_libs=C_LIBS)
    assert info.extra_libraries == []
    assert resolve_flags(info, {}, C_LIBS)["pkg-config"] is False
    assert _flags(info)["new"] is True  # boot check assumed pkg-config False, as rendering does


def test_c_lib_only_in_pruned_executable_does_not_activate_rule():
    text = _CLIB_HEAD + "\nexecutable t\n  buildable: False\n  extra-libraries: z\n"
    info = parse_cabal(text, c_libs=C_LIBS)
    assert resolve_flags(info, {}, C_LIBS)["pkg-config"] is False
    assert _flags(info)["new"] is True


def test_c_lib_in_used_sublibrary_activates_rule_for_boot_check():
    text = (
        _CLIB_HEAD.replace("build-depends: base\n", "build-depends: base, n:extra\n", 1)
        + "\nlibrary extra\n  extra-libraries: z\n"
    )
    info = parse_cabal(text, c_libs=C_LIBS)
    assert resolve_flags(info, {}, C_LIBS)["pkg-config"] is True
    assert _flags(info)["new"] is False


_PATCHED = (
    "name: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
    "  if os(linux) || impl(ghc >= 9.12)\n    build-depends: foo\n"
)


def _recipe(ov):
    info = parse_cabal(_PATCHED)
    return render_package(
        info, "1", "s", None, "r", ov, dep_versions={"foo": "1.0"}, boot={"base"}, c_libs={}
    )["recipe.yaml"]


def test_patched_selector_uses_free_impl_evaluation():
    assert "- if: linux" not in _recipe({"patches": ["p.patch"]})
    # unpatched, impl() is evaluated for ghc 9.10.3: the dep is linux-only
    assert "- if: linux" in _recipe({})


def _flip_cabal(alt_body: str) -> str:
    return (
        "name: n\nversion: 1\n\nflag new\n  default: True\n\nlibrary\n  build-depends: base\n"
        "  if flag(new)\n    build-depends: base >= 5\n  else\n" + alt_body
    )


def test_flip_requires_zero_violations_for_alternate_value():
    other = "    build-depends: base < 4\n"  # alternate value also violates
    with pytest.warns(UserWarning, match="new"):
        info = parse_cabal(_flip_cabal(other))
    assert _flags(info)["new"] is True


def test_flip_blocked_by_unrelated_violation_in_alternate():
    text = _flip_cabal("    build-depends: base\n") + "\nexecutable t\n  build-depends: base < 4\n"
    with pytest.warns(UserWarning, match="new"):
        info = parse_cabal(text)
    assert _flags(info)["new"] is True


def test_flip_when_alternate_is_clean():
    assert _flags(parse_cabal(_flip_cabal("    build-depends: base\n")))["new"] is False


def test_apostrophes_are_literal_in_common_stanza_names():
    text = (
        "name: n\nversion: 1\n\ncommon 'native'\n  build-depends: exe-dep\n\n"
        "library\n  import: 'native'\n  build-depends: base\n"
    )
    assert [d.name for d in parse_cabal(text).deps] == ["exe-dep", "base"]


def test_double_quoted_common_name_still_unquoted():
    text = (
        'name: n\nversion: 1\n\ncommon "a b"\n  build-depends: exe-dep\n\n'
        'library\n  import: "a b"\n  build-depends: base\n'
    )
    assert "exe-dep" in [d.name for d in parse_cabal(text).deps]


@pytest.mark.parametrize(
    ("rng", "ok"),
    [
        ("== {4.19, 4.21}&&<5", False),
        ("== {4.19, 4.20.2.0}&&<5", True),
        (">=4.9&&<5", True),
        (">=4.9&&<4.10", False),
        ("<4||>=4.20", True),
        ("^>=4.20&&>=4.9", True),
    ],
)
def test_build_depends_range_fused_operators(rng, ok):
    assert version_in_range(rng, BASE, allow_sets=True) is ok


def test_condition_path_still_rejects_fused_operators():
    with pytest.raises(CondError):
        version_in_range(">=4.9&&<5", BASE)
