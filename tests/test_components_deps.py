"""cabal-version bare-name shadowing, build tools, patch-aware sublibrary stripping, vendored dirs."""

from __future__ import annotations

from hackage_conda.cabal import CabalInfo, parse_cabal
from hackage_conda.generate import dir_still_referenced, generate_offline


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


def _tools(info: CabalInfo) -> dict[str, str | None]:
    return {t.name: t.condition for t in info.build_tools}


_TOOLS = (
    "cabal-version: 3.0\nname: n\nversion: 1\n\n"
    "common c\n  build-tool-depends: happy:happy >=1.19\n\n"
    "library\n  import: c\n  build-depends: base\n"
    "  build-tool-depends: alex:alex, hsc2hs:hsc2hs, n:mytool, weird:w2 >=1\n"
    "  build-tools: alex >=3, mytool\n"
    "  if os(windows)\n    build-tool-depends: wintool:wt\n\n"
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


def test_dir_reference_with_dot_prefix_and_unreferenced():
    assert dir_still_referenced(_refs("./cbits/x.c"), "cbits", {})
    assert not dir_still_referenced(_refs("other/x.c"), "cbits", {})
