import pytest

from hackage_conda.cabal import parse_cabal
from hackage_conda.generate import render_package, resolve_flags

C_LIBS = {"z": "zlib", "zlib": "zlib"}

CABAL = """\
name: n
version: 1

flag pkg-config
  default: False
  manual: True

flag bundled-c-z
  default: True
  manual: True

flag other
  default: False
  manual: True

library
  build-depends: base
  if !flag(pkg-config)
    build-depends: no-pc-dep
  if flag(pkg-config)
    pkgconfig-depends: zlib
  else
    extra-libraries: z
"""

PRUNE = """\
name: n
version: 1

flag pkg-config
  default: False
  manual: True

library
  build-depends: base
  extra-libraries: z

executable tool
  build-depends: base, exe-dep
  if !flag(pkg-config)
    buildable: False
"""


def _sh(ov):
    info = parse_cabal(CABAL)
    return render_package(info, "1", "s", None, "r", ov, boot=set(), c_libs=C_LIBS)["build.sh"]


def test_override_does_not_hide_c_lib_flipped_flags_in_build_sh():
    sh = _sh({"flags": ["-f other"]})
    assert "-f pkg-config" in sh
    assert "-f-bundled-c-z" in sh
    assert "-f other" in sh


def test_flags_rendered_sorted():
    sh = _sh({"flags": ["-f other"]})
    line = next(ln for ln in sh.splitlines() if "-f pkg-config" in ln)
    assert line.index("-f-bundled-c-z") < line.index("-f other") < line.index("-f pkg-config")


def test_explicit_override_equal_to_default_still_rendered():
    sh = _sh({"flags": ["-f -other"]})
    assert "-f-other" in sh


def test_resolved_flags_cover_c_lib_rule():
    info = parse_cabal(CABAL)
    assert resolve_flags(info, {"flags": ["-f other"]}, C_LIBS) == {
        "pkg-config": True,
        "bundled-c-z": False,
        "other": True,
    }


def test_c_lib_flippable_flag_does_not_prune_component():
    info = parse_cabal(PRUNE)
    assert info.pruned_flags == {}
    out = render_package(info, "1", "s", None, "r", {}, boot=set(), c_libs=C_LIBS)
    assert "haskell-exe-dep" in out["recipe.yaml"]


AUTO = """\
name: n
version: 1

flag on-flag
  default: True

flag off-flag
  default: False

library
  build-depends: base
"""


def _auto_sh(ov):
    info = parse_cabal(AUTO)
    return render_package(info, "1", "s", None, "r", ov, boot=set(), c_libs={})["build.sh"]


def test_automatic_flags_pinned_to_default():
    sh = _auto_sh({})
    assert "-f-off-flag -f on-flag" in sh


def test_override_flips_automatic_flag_pin():
    sh = _auto_sh({"flags": ["-f -on-flag", "-f off-flag"]})
    assert "-f off-flag -f-on-flag" in sh


def test_c_lib_flippable_flag_pinned_when_not_overridden():
    sh = _sh({})
    assert "-f-bundled-c-z" in sh
    assert "-f pkg-config" in sh


def _boot_cabal(manual: bool = False, body: str = "  if flag(new)\n    build-depends: base >= 5\n"):
    man = "  manual: True\n" if manual else ""
    return (
        f"name: n\nversion: 1\n\nflag new\n  default: True\n{man}\n"
        "flag other\n  default: True\n\n"
        f"library\n  build-depends: base\n{body}"
    )


def _boot_sh(text, ov=None, overrides=()):
    info = parse_cabal(text, overrides)
    return render_package(info, "1", "s", None, "r", ov or {}, boot={"base"}, c_libs={})["build.sh"]


def test_automatic_flag_impossible_on_boot_libs_is_flipped_and_pinned():
    sh = _boot_sh(_boot_cabal())
    assert "-f-new" in sh
    assert "-f other" in sh  # unrelated flag unchanged


def test_flipped_flag_prunes_with_flipped_value():
    text = (
        _boot_cabal()
        + "\nexecutable tool\n  build-depends: base, exe-dep\n  if !flag(new)\n    buildable: False\n"
    )
    info = parse_cabal(text)
    assert [(f.name, f.default) for f in info.flags] == [("new", False), ("other", True)]
    assert info.pruned_flags == {"new": False}


@pytest.mark.parametrize("qual", ["base:base", "base:{base}"])
def test_qualified_main_library_boot_ref_flips_flag(qual):
    text = (
        "cabal-version: 3.4\nname: n\nversion: 1\n\nflag legacy\n  default: True\n\n"
        f"library\n  if flag(legacy)\n    build-depends: {qual} < 4.20\n"
        "  else\n    build-depends: base >= 4.20\n"
    )
    info = parse_cabal(text)
    assert [(f.name, f.default) for f in info.flags] == [("legacy", False)]


def test_manual_flag_is_never_flipped():
    assert "-f new" in _boot_sh(_boot_cabal(manual=True))


def test_override_wins_over_boot_check():
    assert "-f new" in _boot_sh(_boot_cabal(), overrides=[("new", True)])
    assert "-f new" in _boot_sh(_boot_cabal(), ov={"flags": ["-f new"]})


def test_both_values_impossible_keeps_default_and_warns():
    body = "  if flag(new)\n    build-depends: base >= 5\n  else\n    build-depends: base < 4\n"
    with pytest.warns(UserWarning, match="new"):
        info = parse_cabal(_boot_cabal(body=body))
    assert {f.name: f.default for f in info.flags} == {"new": True, "other": True}


def test_set_range_in_build_depends_counts_for_boot_check():
    body = "  if flag(new)\n    build-depends: base ^>= {4.19, 4.21}\n"
    info = parse_cabal(_boot_cabal(body=body))
    assert not {f.name: f.default for f in info.flags}["new"]
    body = "  if flag(new)\n    build-depends: base == {4.19, 4.20.2.0}\n"
    info = parse_cabal(_boot_cabal(body=body))
    assert {f.name: f.default for f in info.flags}["new"]


def test_violation_in_used_executable_flips_by_component_name():
    text = (
        _boot_cabal(body="") + "\nexecutable tool\n  if flag(new)\n    build-depends: base >= 5\n"
    )
    info = parse_cabal(text)
    assert not {f.name: f.default for f in info.flags}["new"]


def test_c_lib_flags_are_never_flipped():
    text = (
        "name: n\nversion: 1\n\nflag pkg-config\n  default: True\n\n"
        "flag bundled-c-z\n  default: True\n\nlibrary\n  build-depends: base\n"
        "  if flag(pkg-config) || flag(bundled-c-z)\n    build-depends: base >= 5\n"
    )
    info = parse_cabal(text)
    assert {f.name: f.default for f in info.flags} == {"pkg-config": True, "bundled-c-z": True}


def test_c_lib_flag_effective_value_is_used_for_other_flags():
    text = (
        "name: n\nversion: 1\n\nflag pkg-config\n  default: False\n\nflag new\n  default: True\n\n"
        "library\n  build-depends: base\n  pkgconfig-depends: libz\n"
        "  if flag(new) && flag(pkg-config)\n    build-depends: base >= 5\n"
    )
    assert {f.name: f.default for f in parse_cabal(text, c_libs={"libz": "zlib"}).flags}[
        "new"
    ] is False
    assert {f.name: f.default for f in parse_cabal(text).flags}["new"] is True


def test_unconditional_impossible_bound_is_not_blamed_on_flags():
    sh = _boot_sh(_boot_cabal(body="  build-depends: base < 4\n"))
    assert "-f new" in sh
    assert "-f other" in sh


def test_unbuildable_main_library_is_not_a_flip_criterion():
    info = parse_cabal(_boot_cabal(body="  if flag(new)\n    buildable: False\n"))
    assert {f.name: f.default for f in info.flags} == {"new": True, "other": True}


def test_os_conditional_boot_bound_does_not_flip():
    body = "  if flag(new) && os(windows)\n    build-depends: base >= 5\n"
    assert "-f new" in _boot_sh(_boot_cabal(body=body))


def test_unknown_package_and_satisfiable_bound_do_not_flip():
    body = "  if flag(new)\n    build-depends: some-pkg >= 99, template-haskell >= 2.20\n"
    assert "-f new" in _boot_sh(_boot_cabal(body=body))


def test_version_in_range_handles_trailing_zero_versions():
    from hackage_conda.conditions import CondError, version_in_range

    base = (4, 20, 2, 0)
    assert version_in_range(">=4.5 && <5", base)
    assert not version_in_range("== 4.20.2", base)  # no zero padding in Cabal
    assert version_in_range("== 4.20.2.0", base)
    assert version_in_range(">= 4.20.2", base)
    assert version_in_range("^>= 4.20", base)
    assert not version_in_range(">= 5", base)
    assert not version_in_range("< 4.20", base)
    assert version_in_range("== {4.19, 4.20.2.0}", base, allow_sets=True)
    assert not version_in_range("== {4.19, 4.20.2}", base, allow_sets=True)
    assert version_in_range("^>= {4.19, 4.20}", base, allow_sets=True)
    with pytest.raises(CondError):
        version_in_range("== {4.19, 4.20.2.0}", base)


def test_boot_violation_in_component_unbuildable_under_c_lib_rule_is_ignored():
    text = (
        _boot_cabal(body="  pkgconfig-depends: libz\n").replace(
            "flag other", "flag pkg-config\n  default: False\n\nflag other"
        )
        + "\nexecutable tool\n  build-depends: base\n  if flag(pkg-config)\n    buildable: False\n"
        "  if flag(new)\n    build-depends: base >= 5\n"
    )
    info = parse_cabal(text, c_libs={"libz": "zlib"})
    assert {f.name: f.default for f in info.flags}["new"] is True


def test_boot_violation_in_component_buildable_under_c_lib_rule_still_flips():
    text = (
        _boot_cabal(body="  pkgconfig-depends: libz\n").replace(
            "flag other", "flag pkg-config\n  default: False\n\nflag other"
        )
        + "\nexecutable tool\n  build-depends: base\n  if !flag(pkg-config)\n    buildable: False\n"
        "  if flag(new)\n    build-depends: base >= 5\n"
    )
    info = parse_cabal(text, c_libs={"libz": "zlib"})
    assert {f.name: f.default for f in info.flags}["new"] is False


def test_flip_vetoed_when_alternate_violates_on_any_os():
    body = (
        "  if flag(new)\n    build-depends: base >= 5\n"
        "  if !flag(new) && os(windows)\n    build-depends: base < 4\n"
    )
    with pytest.warns(UserWarning, match="new"):
        info = parse_cabal(_boot_cabal(body=body))
    assert {f.name: f.default for f in info.flags}["new"] is True


def test_flip_not_vetoed_by_bound_in_component_unbuildable_on_that_os():
    text = (
        _boot_cabal()
        + "\nexecutable tool\n  build-depends: base\n  if os(windows)\n    buildable: False\n"
        "  if !flag(new) && os(windows)\n    build-depends: base < 4\n"
    )
    info = parse_cabal(text)
    assert {f.name: f.default for f in info.flags}["new"] is False


def test_flip_vetoed_by_bound_in_component_buildable_on_that_os():
    text = (
        _boot_cabal()
        + "\nexecutable tool\n  build-depends: base\n  if os(osx)\n    buildable: False\n"
        "  if !flag(new) && os(windows)\n    build-depends: base < 4\n"
    )
    with pytest.warns(UserWarning, match="new"):
        info = parse_cabal(text)
    assert {f.name: f.default for f in info.flags}["new"] is True


def test_flip_vetoed_by_arch_guarded_alternate_bound():
    body = (
        "  if flag(new)\n    build-depends: base >= 5\n"
        "  if !flag(new) && arch(aarch64)\n    build-depends: base < 4\n"
    )
    with pytest.warns(UserWarning, match="new"):
        info = parse_cabal(_boot_cabal(body=body))
    assert {f.name: f.default for f in info.flags}["new"] is True


def test_patched_os_selector_any_arch_and_flags():
    from hackage_conda.conditions import condition_oses_any_flags

    cond = "os(linux) && (!flag(opt) || arch(aarch64))"
    assert condition_oses_any_flags(cond) == frozenset({"linux"})
    text = (
        "name: n\nversion: 1\n\nflag opt\n  default: True\n\n"
        f"library\n  build-depends: base\n  if {cond}\n    build-depends: lin-dep\n"
        "  if arch(aarch64) || !arch(aarch64)\n    build-depends: all-dep\n"
    )
    info = parse_cabal(text)
    out = render_package(
        info, "1", "s", None, "r", {"patches": ["p.patch"]}, boot={"base"}, c_libs={}
    )["recipe.yaml"]
    assert "TODO: conditional dep" not in out
    lines = out.splitlines()
    assert any(ln.strip() == "- if: linux" for ln in lines)
    assert not any(ln.strip().startswith("- if:") and "all" in ln for ln in lines)
    assert sum(ln.strip() == "- if: linux" for ln in lines) <= 2  # lin-dep only (build/run)


def test_override_still_prunes_and_contradiction_raises():
    info = parse_cabal(PRUNE, [("pkg-config", False)])
    assert info.pruned_flags == {"pkg-config": False}
    with pytest.raises(ValueError, match="same overrides"):
        render_package(
            info, "1", "s", None, "r", {"flags": ["-f pkg-config"]}, boot=set(), c_libs={}
        )
