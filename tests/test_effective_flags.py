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


def test_override_still_prunes_and_contradiction_raises():
    info = parse_cabal(PRUNE, [("pkg-config", False)])
    assert info.pruned_flags == {"pkg-config": False}
    with pytest.raises(ValueError, match="same overrides"):
        render_package(
            info, "1", "s", None, "r", {"flags": ["-f pkg-config"]}, boot=set(), c_libs={}
        )
