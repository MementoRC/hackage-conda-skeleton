"""cabal-version bare-name shadowing, build tools, patch-aware sublibrary stripping, vendored dirs."""

from __future__ import annotations

import pytest

from hackage_conda.cabal import CabalInfo, parse_cabal
from hackage_conda.generate import dir_still_referenced, generate_offline, render_package


def _names(info: CabalInfo) -> set[str]:
    return {d.name for d in info.deps}


def _shadow(version: str) -> str:
    return (
        f"cabal-version: {version}\nname: n\nversion: 1\n\n"
        "library\n  build-depends: base, foo\n\n"
        "library foo\n  build-depends: base, foo-dep\n"
    )


def test_bare_name_is_internal_sublib_before_3_4():
    info = parse_cabal(_shadow("3.0"))
    assert _names(info) == {"base", "foo-dep"}
    assert info.sublibraries[0].used is True


def test_bare_name_without_cabal_version_keeps_legacy_rule():
    info = parse_cabal(_shadow("").replace("cabal-version: \n", ""))
    assert "foo" not in _names(info)


def test_bare_name_is_external_from_3_4():
    info = parse_cabal(_shadow("3.4"))
    assert _names(info) == {"base", "foo"}
    assert info.sublibraries[0].used is False  # not referenced: bare `foo` is external now


def test_qualified_sublib_still_works_from_3_4():
    text = _shadow("3.4").replace("base, foo\n", "base, n:foo, n:{foo}\n", 1)
    info = parse_cabal(text)
    assert _names(info) == {"base", "foo-dep"}
    assert info.sublibraries[0].used is True


def test_qualified_dep_on_shadowing_internal_name_is_internal_before_3_4():
    text = _shadow("3.0").replace("base, foo\n", "base, foo:bar\n", 1)
    info = parse_cabal(text)
    assert _names(info) == {"base", "foo-dep"}
    assert info.sublibraries[0].used is True


def test_qualified_dep_on_same_name_is_external_from_3_4():
    text = _shadow("3.4").replace("base, foo\n", "base, foo:bar\n", 1)
    info = parse_cabal(text)
    assert "foo" in _names(info)
    assert info.sublibraries[0].used is False


def test_cabal_version_range_uses_lower_bound():
    from hackage_conda.cabal import _cabal_version

    assert _cabal_version("3.4") == (3, 4)
    assert _cabal_version("<3.4 && >=2.0") == (2, 0)
    assert _cabal_version(">=1.10") == (1, 10)
    assert _cabal_version("== 3.6") == (3, 6)
    assert _cabal_version("^>=3.0") == (3, 0)
    assert _cabal_version("> 1.8") == (1, 8)
    assert _cabal_version("<3.4") == ()
    assert _cabal_version("") == ()


def test_legacy_range_cabal_version_keeps_internal_shadowing():
    info = parse_cabal(_shadow("<3.4 && >=2.0"))
    assert _names(info) == {"base", "foo-dep"}
    info = parse_cabal(_shadow(">=3.4"))
    assert _names(info) == {"base", "foo"}


def test_render_with_patches_rejects_pruned_info():
    info = parse_cabal(_SUBS)  # default parse prunes the unused sublibrary
    assert info.pruned
    with pytest.raises(ValueError, match="prune"):
        render_package(
            info, "1", "s", None, "r", {"patches": ["p.patch"]}, boot={"base"}, c_libs={}
        )


def test_render_with_patches_accepts_unpruned_info():
    info = parse_cabal(_SUBS, prune=False)
    assert not info.pruned
    files = render_package(
        info, "1", "s", None, "r", {"patches": ["p.patch"]}, boot={"base"}, c_libs={}
    )
    assert "drop sublibrary" not in files["build.sh"]


def _tools(info: CabalInfo) -> dict[str, str | None]:
    return {t.name: t.condition for t in info.build_tools}


_TOOLS = (
    "cabal-version: 3.0\nname: n\nversion: 1\n\n"
    "common c\n  build-tool-depends: happy:happy >=1.19\n\n"
    "library\n  import: c\n  build-depends: base\n"
    "  build-tool-depends: alex:alex, hsc2hs:hsc2hs, n:mytool, weird:w2 >=1\n"
    "  if os(windows)\n    build-tool-depends: wintool:wt\n\n"
    "executable mytool\n  build-depends: base\n"
)

# build-tools is legacy: Cabal rejects it from cabal-version 3.0
_LEGACY_TOOLS = (
    "cabal-version: >=1.10\nname: n\nversion: 1\n\n"
    "library\n  build-depends: base\n"
    '  build-tools: alex >=3, "happy", my_tool+x, n, mytool, a_b:c_d\n\n'
    "executable mytool\n  build-depends: base\n"
)


def test_build_tools_collected_skipping_self():
    tools = _tools(parse_cabal(_TOOLS))
    assert set(tools) == {"happy", "alex", "hsc2hs", "weird", "wintool"}
    assert tools["alex"] is None
    assert tools["wintool"] == "os(windows)"


def test_build_tools_render_as_build_requirements():
    _, files = generate_offline(_TOOLS, "1", {})
    recipe = files["recipe.yaml"]
    build = recipe.split("  host:")[0]
    assert "    - alex\n" in build
    assert "    - happy\n" in build
    assert "hsc2hs" not in recipe
    assert "    - haskell-weird\n" in build
    assert "# TODO: verify build tool weird is packaged as haskell-weird" in build
    assert "mytool" not in recipe
    assert "- if: win\n      then:\n        - haskell-wintool" in build


def test_legacy_build_tools_quoted_and_exe_charset():
    tools = _tools(parse_cabal(_LEGACY_TOOLS))
    # quoted name kept, `_`/`+` not truncated, package-named bare tool kept (no such exe),
    # local executable skipped
    assert set(tools) == {"alex", "happy", "my_tool+x", "n", "a_b"}


def test_build_tool_depends_quoted_and_underscored():
    text = (
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
        '  build-tool-depends: "my_pkg:my_exe" >=1, other+x:e\n'
    )
    info = parse_cabal(text)
    assert {t.name: t.constraint for t in info.build_tools} == {"my_pkg": ">=1", "other+x": ""}


def test_bare_tool_named_like_package_skipped_only_for_local_exe():
    base = "cabal-version: >=1.10\nname: n\nversion: 1\n\nlibrary\n  build-tools: n\n"
    assert _tools(parse_cabal(base)) == {"n": None}
    assert _tools(parse_cabal(base + "\nexecutable n\n  build-depends: base\n")) == {}


def test_tool_version_bounds_not_in_recipe():
    # library deps are pinned to one resolved version, never converted from ranges; so are tools
    _, files = generate_offline(_TOOLS, "1", {})
    assert ">=1.19" not in files["recipe.yaml"]


def test_cabal_install_maps_to_executable_package():
    text = (
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
        "  build-tool-depends: cabal-install:cabal\n"
    )
    build = generate_offline(text, "1", {})[1]["recipe.yaml"].split("  host:")[0]
    assert "    - cabal\n" in build
    assert "haskell-cabal-install" not in build


def test_drop_tools_drops_tools_only():
    _, files = generate_offline(_TOOLS, "1", {"drop_tools": ["alex"]})
    build = files["recipe.yaml"].split("  host:")[0]
    assert "    - alex\n" not in build
    assert "    - happy\n" in build


def test_drop_deps_keeps_tools():
    _, files = generate_offline(_TOOLS, "1", {"drop_deps": ["alex", "happy"]})
    assert "    - alex\n" in files["recipe.yaml"].split("  host:")[0]


def test_drop_tools_is_an_allowed_override_key():
    from hackage_conda.overrides import validate

    assert validate({"drop_tools": ["alex"]}) == {"drop_tools": ["alex"]}


def test_no_build_tools_no_change():
    _, files = generate_offline("name: n\nversion: 1\n\nlibrary\n  build-depends: base\n", "1", {})
    assert "TODO: verify build tool" not in files["recipe.yaml"]


_SUBS = (
    "cabal-version: 3.0\nname: n\nversion: 1\n\n"
    "library\n  build-depends: base\n\n"
    "library extra\n  build-depends: base, extra-dep\n"
)


def test_sublibs_stripped_without_patches():
    info, files = generate_offline(_SUBS, "1", {})
    assert "drop sublibrary extra" in files["build.sh"]
    assert "extra-dep" not in _names(info)


def test_sublibs_kept_with_patches():
    info, files = generate_offline(_SUBS, "1", {"patches": ["fix.patch"]})
    assert "drop sublibrary" not in files["build.sh"]
    assert "extra-dep" in _names(info)
    assert all(s.used for s in info.sublibraries)


def test_parse_without_prune_marks_sublibs_used():
    info = parse_cabal(_SUBS, prune=False)
    assert all(s.used for s in info.sublibraries)
    assert "extra-dep" in _names(info)


def _refs(*paths: str, cond: str | None = None) -> CabalInfo:
    info = CabalInfo()
    info.source_refs = [(p, cond) for p in paths]
    return info


def test_dir_reference_is_case_insensitive():
    assert dir_still_referenced(_refs("CBits/x.c"), "cbits", {})
    assert dir_still_referenced(_refs("cbits/x.c"), "CBITS", {})


def test_dir_reference_is_literal_not_glob_or_regex():
    assert not dir_still_referenced(_refs("cbitsX/x.c"), "cbits", {})
    assert not dir_still_referenced(_refs("cbit./x.c"), "cbits", {})
    assert dir_still_referenced(_refs("lib[1]/x.c"), "lib[1]", {})


def test_dir_reference_wildcard_component_keeps_dir():
    assert dir_still_referenced(_refs("cb*/x.c"), "cbits", {})


def test_dir_reference_is_normalised():
    assert dir_still_referenced(_refs("cbits//x.c"), "cbits", {})
    assert dir_still_referenced(_refs("cbits\\x.c"), "cbits", {})
    assert dir_still_referenced(_refs("src/../cbits/x.c"), "cbits", {})
    assert not dir_still_referenced(_refs("cbits/../other/x.c"), "cbits", {})
    assert not dir_still_referenced(_refs("../cbits/x.c"), "cbits", {})


def test_dir_reference_multi_component_on_boundaries():
    assert dir_still_referenced(_refs("vendor/zlib/x.c"), "vendor/zlib", {})
    assert dir_still_referenced(_refs("./Vendor//ZLIB/inc"), "vendor/zlib", {})
    assert not dir_still_referenced(_refs("vendor/zlib2/x.c"), "vendor/zlib", {})
    assert not dir_still_referenced(_refs("vendor/other/x.c"), "vendor/zlib", {})
    assert not dir_still_referenced(_refs("vendor"), "vendor/zlib", {})
    assert dir_still_referenced(_refs("vendor/*/x.c"), "vendor/zlib", {})


def test_dir_reference_with_dot_prefix_and_unreferenced():
    assert dir_still_referenced(_refs("./cbits/x.c"), "cbits", {})
    assert not dir_still_referenced(_refs("other/x.c"), "cbits", {})
