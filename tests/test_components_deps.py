"""cabal-version bare-name shadowing, build tools, patch-aware sublibrary stripping, vendored dirs."""

from __future__ import annotations

import pytest

from hackage_conda.cabal import CabalInfo, parse_cabal
from hackage_conda.generate import (
    build_tool_deps,
    dir_still_referenced,
    generate_offline,
    render_package,
)
from hackage_conda.mapping import load_build_tools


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
    assert [(s.name, s.used) for s in info.sublibraries] == [("foo", True)]
    assert "foo-dep" in _names(info)


def test_bare_name_is_external_from_3_4():
    info = parse_cabal(_shadow("3.4"))
    assert _names(info) == {"base", "foo"}
    assert info.sublibraries[0].used is False  # not referenced: bare `foo` is external now


def test_qualified_sublib_still_works_from_3_4():
    text = _shadow("3.4").replace("base, foo\n", "base, n:foo, n:{foo}\n", 1)
    info = parse_cabal(text)
    assert _names(info) == {"base", "foo-dep"}
    assert info.sublibraries[0].used is True


def test_qualified_dep_on_other_member_keeps_external_before_3_4():
    text = _shadow("3.0").replace("base, foo\n", "base, foo:bar\n", 1)
    info = parse_cabal(text)
    assert "foo" in _names(info)  # foo:bar is not the main-library member
    assert info.sublibraries[0].used is False


def test_qualified_set_with_main_member_is_both_before_3_4():
    text = _shadow("3.0").replace("base, foo\n", "base, foo:{foo,bar}\n", 1)
    info = parse_cabal(text)
    assert "foo" in _names(info)  # bar is external
    assert "foo-dep" in _names(info)  # the local sublib is used
    assert info.sublibraries[0].used is True


def test_qualified_main_member_only_is_internal_before_3_4():
    text = _shadow("3.0").replace("base, foo\n", "base, foo:foo\n", 1)
    info = parse_cabal(text)
    assert _names(info) == {"base", "foo-dep"}
    assert info.sublibraries[0].used is True


def test_unsafe_sublib_deps_count_as_used():
    text = (
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n\n"
        'library "a b"\n  hs-source-dirs: x\n  build-depends: base, n:helper, odd-dep\n\n'
        "library helper\n  build-depends: base, helper-dep\n"
    )
    info = parse_cabal(text)
    assert {s.name: s.used for s in info.sublibraries} == {"a b": True, "helper": True}
    assert {"odd-dep", "helper-dep"} <= _names(info)


def test_sed_tool_is_not_emitted_on_its_own():
    text = "name: n\nversion: 1\n\nlibrary\n  build-depends: base\n  build-tools: sed\n"
    build = generate_offline(text, "1", {})[1]["recipe.yaml"].split("  host:")[0]
    assert "    - sed\n" not in build


def test_cxx_tool_maps_to_cxx_compiler():
    text = "name: n\nversion: 1\n\nlibrary\n  build-depends: base\n  build-tools: g++\n"
    build = generate_offline(text, "1", {})[1]["recipe.yaml"].split("  host:")[0]
    assert "    - ${{ compiler('cxx') }}\n" in build


def test_tool_pin_resolved_across_aliases():
    text = (
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
        "  build-tools: cabal\n  build-tool-depends: cabal-install:cabal\n"
    )
    ov = {"dep_versions": {"cabal-install": "3.10"}}
    recipe = generate_offline(text, "1", ov)[1]["recipe.yaml"]
    assert "    - cabal ==${{ tool_cabal_version }}\n" in recipe
    assert 'tool_cabal_version: "3.10"' in recipe


def test_conflicting_tool_pins_raise():
    text = (
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
        "  build-tools: cabal\n  build-tool-depends: cabal-install:cabal\n"
    )
    ov = {"dep_versions": {"cabal-install": "3.10", "cabal": "3.8"}}
    with pytest.raises(ValueError, match="conflicting"):
        generate_offline(text, "1", ov)


def test_tool_context_key_collision_with_library_raises():
    text = (
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base, tool-alex\n"
        "  build-tool-depends: alex:alex\n"
    )
    with pytest.raises(ValueError, match="tool_alex_version"):
        generate_offline(text, "1", {})


def test_quoted_path_decodes_escapes():
    text = (
        'name: n\nversion: 1\nlicense-file: "LICENSE \\"COPY\\".txt", "a\\\\b", plain\n\n'
        "library\n  build-depends: base\n"
    )
    assert parse_cabal(text).license_files == ['LICENSE "COPY".txt', "a\\b", "plain"]


def test_quoted_path_decodes_haskell_escapes():
    text = (
        "name: n\nversion: 1\n"
        'license-file: "licenses/Vendor\\\'s License.txt", "a\\tb\\n", "\\65\\x42\\o103\\&1", '
        '"x\\SOH\\DELy"\n\nlibrary\n  build-depends: base\n'
    )
    assert parse_cabal(text).license_files == [
        "licenses/Vendor's License.txt",
        "a\tb\n",
        "ABC1",
        "x\x01\x7fy",
    ]


def test_quoted_path_removes_string_gaps():
    text = (
        'name: n\nversion: 1\nlicense-file: "vendor/zlib/\\ \\LICENSE", "a\\  \\b", "c\\\\d"\n\n'
        "library\n  build-depends: base\n"
    )
    assert parse_cabal(text).license_files == ["vendor/zlib/LICENSE", "ab", "c\\d"]


def test_shell_build_tools_need_no_package():
    text = (
        "cabal-version: >=1.10\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
        "  build-tools: bash, sh\n"
    )
    recipe = generate_offline(text, "1", {})[1]["recipe.yaml"]
    assert "haskell-bash" not in recipe
    assert "haskell-sh" not in recipe


_SUPPLIED_TOOLS = [
    "ghc-pkg", "runghc", "runhaskell", "haddock", "hpc", "grep", "coreutils", "gawk", "awk",
    "sed", "bash", "sh", "ghc", "hsc2hs",
]  # fmt: skip


def test_tools_supplied_by_template_or_ghc_emit_no_package():
    text = (
        "cabal-version: >=1.10\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
        f"  build-tools: {', '.join(_SUPPLIED_TOOLS)}\n"
    )
    recipe = generate_offline(text, "1", {})[1]["recipe.yaml"]
    assert "haskell-" not in recipe.replace("haskell-n", "")
    assert "build tool" not in recipe


def test_dep_versions_pin_on_null_mapped_tool_raises():
    text = (
        "cabal-version: >=1.10\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
        "  build-tools: hsc2hs\n"
    )
    with pytest.raises(ValueError, match="hsc2hs"):
        generate_offline(text, "1", {"dep_versions": {"hsc2hs": "1.0"}})


def test_tool_alias_context_key_emitted_once():
    text = (
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
        "  if os(windows)\n    build-tools: cabal\n"
        "  else\n    build-tool-depends: cabal-install:cabal\n"
    )
    ov = {"dep_versions": {"cabal-install": "3.12.1.0"}}
    recipe = generate_offline(text, "1", ov)[1]["recipe.yaml"]
    assert recipe.count("tool_cabal_version:") == 1
    assert recipe.count("cabal ==${{ tool_cabal_version }}") == 2


def test_dep_versions_pin_on_compiler_tool_raises():
    text = "name: n\nversion: 1\n\nlibrary\n  build-depends: base\n  build-tools: g++\n"
    with pytest.raises(ValueError, match="invalid"):
        generate_offline(text, "1", {"dep_versions": {"g++": "13"}})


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
    recipe = files["recipe.yaml"]
    assert "TODO: verify build tool" not in recipe
    assert "TODO: map build tool" not in recipe
    build = recipe.split("  build:\n", 1)[1].split("  host:")[0]
    reqs = [ln.strip() for ln in build.splitlines() if ln.strip().startswith("- ")]
    assert reqs[:3] == [
        "- ${{ compiler('c') }}",
        "- ${{ stdlib('c') }}",
        "- ghc ==${{ ghc_version }}",
    ]
    assert reqs[3:] == [
        "- ${{ m2 }}bash",
        "- ${{ m2 }}coreutils",
        "- ${{ m2 }}sed",
        "- ${{ m2 }}grep",
        "- if: win",
        "- m2-gawk",
    ]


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
    assert [(s.name, s.used) for s in info.sublibraries] == [("extra", True)]


def test_parse_without_prune_marks_sublibs_used():
    info = parse_cabal(_SUBS, prune=False)
    assert [(s.name, s.used) for s in info.sublibraries] == [("extra", True)]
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
    assert dir_still_referenced(_refs("cbits/../other/x.c"), "cbits", {})  # raw components
    assert not dir_still_referenced(_refs("other/x.c"), "cbits", {})
    assert dir_still_referenced(_refs("../cbits/x.c"), "cbits", {})  # `/` is a separator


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


# --- B1: settlement drops count as pruning -------------------------------------------------


def test_unconditional_unbuildable_executable_marks_pruned():
    text = (
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n\n"
        "executable gone\n  buildable: False\n  build-depends: base, exe-dep\n"
    )
    info = parse_cabal(text)
    assert info.pruned
    assert "exe-dep" not in _names(info)
    with pytest.raises(ValueError, match="prune"):
        render_package(
            info, "1", "s", None, "r", {"patches": ["p.patch"]}, boot={"base"}, c_libs={}
        )
    assert not parse_cabal(text, prune=False).pruned


def test_unconditional_unbuildable_foreign_library_marks_pruned():
    text = (
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n\n"
        "foreign-library gone\n  buildable: False\n  type: native-shared\n"
    )
    assert parse_cabal(text).pruned


def test_buildable_executable_is_not_pruned():
    text = (
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n\n"
        "executable ok\n  build-depends: base\n"
    )
    assert not parse_cabal(text).pruned


# --- B2: tool map runs before the boot filter ----------------------------------------------


def test_legacy_cabal_tool_maps_to_conda_cabal():
    text = (
        "cabal-version: >=1.10\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
        "  build-tools: cabal\n"
    )
    build = generate_offline(text, "1", {})[1]["recipe.yaml"].split("  host:")[0]
    assert "    - cabal\n" in build
    assert "haskell-cabal" not in build


def test_unmapped_boot_named_tool_is_still_skipped():
    info = parse_cabal(
        "cabal-version: >=1.10\nname: n\nversion: 1\n\nlibrary\n  build-tools: containers\n"
    )
    assert build_tool_deps(info, {}, {"containers"}, {}, {}) == ([], [])


# --- B3: dep_versions pins tools like libraries --------------------------------------------


def test_dep_versions_pin_build_tool():
    ov = {"dep_versions": {"alex": "3.5.1.0"}}
    recipe = generate_offline(_TOOLS, "1", ov)[1]["recipe.yaml"]
    build = recipe.split("  host:")[0]
    assert 'tool_alex_version: "3.5.1.0"' in recipe
    assert "    - alex ==${{ tool_alex_version }}\n" in build
    assert "    - happy\n" in build  # no override: bare by design


# --- B4: PATH tools and invalid conda names ------------------------------------------------


_PATH_TOOLS = (
    "cabal-version: >=1.10\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
    "  build-tools: pkg-config, sed, make, perl, gcc, g++, cc, c++, ghc, weird+tool, Mixed\n"
)


def test_path_tools_map_to_system_packages():
    build = generate_offline(_PATH_TOOLS, "1", {})[1]["recipe.yaml"].split("  host:")[0]
    for tool in ("pkg-config", "make", "perl"):
        assert f"    - {tool}\n" in build
    assert "    - sed\n" not in build  # the template's ${{ m2 }}sed covers it
    assert build.count("${{ m2 }}sed") == 1
    assert build.count("    - ${{ compiler('cxx') }}\n") == 1  # g++ and c++ dedupe
    assert build.count("compiler('c')") == 1
    for absent in ("haskell-sed", "haskell-make", "gcc", "g++", "haskell-cc", "haskell-ghc"):
        assert absent not in build
    assert "    - haskell-mixed\n" in build


def test_invalid_conda_name_gets_only_a_todo():
    build = generate_offline(_PATH_TOOLS, "1", {})[1]["recipe.yaml"].split("  host:")[0]
    assert "# TODO: map build tool weird+tool" in build
    assert "weird+tool\n" not in build.replace("# TODO: map build tool weird+tool", "")
    assert "haskell-weird" not in build


# --- B5: quoted sublibrary names -----------------------------------------------------------


_QUOTED_SUB = (
    "cabal-version: 3.0\nname: demo\nversion: 1\n\n"
    "library\n  build-depends: base, demo:helper\n\n"
    'library "helper"\n  build-depends: base, helper-dep\n'
)


def test_quoted_sublibrary_is_resolved_by_unquoted_name():
    info = parse_cabal(_QUOTED_SUB)
    assert [(s.name, s.used) for s in info.sublibraries] == [("helper", True)]
    assert "helper-dep" in _names(info)


def test_unreferenced_quoted_sublibrary_is_never_stripped():
    # the awk drop matches the raw header token, so a quoted header cannot be stripped safely
    text = _QUOTED_SUB.replace("base, demo:helper", "base")
    info, files = generate_offline(text, "1", {})
    assert "drop sublibrary" not in files["build.sh"]
    assert [(s.name, s.used) for s in info.sublibraries] == [("helper", True)]


# --- B6: apostrophes are literal in reference paths ----------------------------------------


def test_dir_reference_keeps_literal_apostrophes():
    assert dir_still_referenced(_refs("zlib'/x.c"), "zlib'", {})
    assert not dir_still_referenced(_refs("zlib/x.c"), "zlib'", {})
    assert dir_still_referenced(_refs("zlib'/x.c"), "zlib", {})  # `'` is a separator: over-keep


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("cc-options", "-include zlib/compat.h"),
        ("cc-options", "-Izlib"),
        ("cc-options", "-I zlib/inc"),
        ("cpp-options", "-iquote zlib"),
        ("cxx-options", "-isystem ./zlib"),
        ("ld-options", "-Lzlib/lib"),
        ("ghc-options", "-optc-Izlib/inc"),
        ("asm-options", "zlib/x.h"),
        ("cmm-options", "-Izlib"),
        ("extra-lib-dirs", "zlib/lib"),
        ("include-dirs", "zlib"),
        ("install-includes", "zlib/zlib.h"),
    ],
)
def test_option_fields_count_as_dir_references(field, value):
    text = (
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
        f"  {field}: {value}\n"
    )
    assert dir_still_referenced(parse_cabal(text), "zlib", {})


def test_option_reference_keeps_vendored_zlib():
    text = (
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
        "  extra-libraries: z\n  c-sources: cbits/wrapper.c\n  cc-options: -include zlib/compat.h\n"
    )
    info = parse_cabal(text)
    assert dir_still_referenced(info, "zlib", {})
    assert not dir_still_referenced(info, "zlibx", {})
    assert not dir_still_referenced(parse_cabal(text.replace("zlib/", "zlibx/")), "zlib", {})


def test_response_file_option_keeps_vendored_zlib():
    text = (
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
        "  extra-libraries: z\n  c-sources: cbits/wrapper.c\n  cc-options: @zlib/compat.rsp\n"
    )
    assert dir_still_referenced(parse_cabal(text), "zlib", {})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ld-options", "-Wl,--version-script=zlib/exports.map"),
        ("ld-options", "-Wl,-rpath,zlib/lib"),
        ("cc-options", "-DX=1:zlib/x.h"),
        ("ghc-options", "-optc=-Izlib/inc"),
    ],
)
def test_option_pieces_split_on_separators_keep_dir(field, value):
    text = (
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
        f"  if os(linux)\n    {field}: {value}\n"
    )
    info = parse_cabal(text)
    assert dir_still_referenced(info, "zlib", {})
    assert not dir_still_referenced(info, "zlibx", {})
    assert not dir_still_referenced(parse_cabal(text.replace("zlib/", "zlibx/")), "zlib", {})


@pytest.mark.parametrize(
    "tool",
    ["gtk2hsC2hs", "gtk2hsTypeGen", "gtk2hsHookGenerator"],
)
def test_legacy_gtk2hs_tools_map_to_buildtools_package(tool):
    text = (
        "cabal-version: >=1.10\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
        f"  build-tools: {tool}\n"
    )
    recipe = generate_offline(text, "1", {})[1]["recipe.yaml"]
    assert "haskell-gtk2hs-buildtools" in recipe
    assert "haskell-haskell-" not in recipe
    assert "verify build tool" not in recipe


@pytest.mark.parametrize(
    ("deps", "pkg"),
    [
        ("c2hs:c2hs", "haskell-c2hs"),
        ("C2hs", "haskell-c2hs"),
        ("cpphs:cpphs", "haskell-cpphs"),
        ("cpphs", "haskell-cpphs"),
    ],
)
def test_c2hs_and_cpphs_map_without_todo(deps, pkg):
    field = "build-tool-depends" if ":" in deps else "build-tools"
    text = (
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
        f"  {field}: {deps}\n"
    )
    recipe = generate_offline(text, "1", {})[1]["recipe.yaml"]
    assert pkg in recipe
    assert "haskell-haskell-" not in recipe
    assert "verify build tool" not in recipe


def test_double_quotes_stripped_at_parse_time():
    text = (
        'cabal-version: 3.0\nname: n\nversion: 1\nlicense-file: "LIC ENSE"\n\n'
        'library\n  build-depends: base\n  c-sources: "cbits/a b.c", cbits/d.c\n'
    )
    info = parse_cabal(text)
    refs = [p for p, _ in info.source_refs]
    assert "cbits/a b.c" in refs
    assert "LIC ENSE" in refs
    assert dir_still_referenced(info, "cbits", {})


# --- structural: option tokens by substring, raw components, per-platform tools -------------


def _opt_info(field: str, value: str) -> CabalInfo:
    return parse_cabal(
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
        f"  {field}: {value}\n"
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ghc-options", "-optP-isystemzlib/compat"),
        ("cc-options", "-Izlib/../compat"),
        ("ld-options", "-Wl,--foo=Zlib\\x"),
        ("cc-options", "-DDIR=zlib"),
    ],
)
def test_option_token_substring_keeps_dir(field, value):
    assert dir_still_referenced(_opt_info(field, value), "zlib", {})


def test_option_token_without_dir_boundary_does_not_keep_dir():
    assert not dir_still_referenced(_opt_info("cc-options", "-Izlibx/inc -DFOO"), "zlib", {})


def test_raw_components_keep_dir_for_path_fields():
    assert dir_still_referenced(_opt_info("c-sources", "zlib/../x.c"), "zlib", {})


def _exe_info(body: str) -> CabalInfo:
    return parse_cabal(
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n\n"
        f"executable e\n  build-depends: base\n{body}"
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("hsc2hs-options", "--cflag=-Izlib/compat"),
        ("main-is", "zlib/test/minigzip.c"),
        ("ld-options", "-Wl,-rpath-link,zlib:cbits"),
        ("x-custom", "see zlib"),
    ],
)
def test_any_field_value_keeps_dir(field, value):
    assert dir_still_referenced(_exe_info(f"  {field}: {value}\n"), "zlib", {})


def test_hs_source_dirs_covers_relative_main_is():
    info = _exe_info("  hs-source-dirs: zlib\n  main-is: Main.hs\n")
    assert dir_still_referenced(info, "zlib", {})


@pytest.mark.parametrize("value", ["zlibx/inc", "libzlib", "-lzlib", "xzlib/a.h"])
def test_no_separator_before_or_after_does_not_keep_dir(value):
    assert not dir_still_referenced(_exe_info(f"  cc-options: {value}\n"), "zlib", {})
    assert not dir_still_referenced(_exe_info(f"  main-is: {value}\n"), "zlib", {})


def test_name_fields_do_not_keep_dir():
    body = "  pkgconfig-depends: zlib\n  extra-libraries: zlib\n  other-modules: Zlib\n"
    assert not dir_still_referenced(_exe_info(body), "zlib", {})


def test_reference_in_pruned_branch_does_not_keep_dir():
    text = (
        "cabal-version: 3.0\nname: n\nversion: 1\n\nflag bundled\n  default: False\n"
        "  manual: False\n\nlibrary\n  build-depends: base\n  if flag(bundled)\n"
        "    hsc2hs-options: --cflag=-Izlib/compat\n"
    )
    info = parse_cabal(text)
    assert not dir_still_referenced(info, "zlib", {"bundled": False})
    assert dir_still_referenced(info, "zlib", {"bundled": True})


def _tool_info(body: str = "") -> CabalInfo:
    return parse_cabal(
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n" + body
    )


def test_gawk_unix_and_non_unix_rendering():
    info = _tool_info("  build-tool-depends: gawk:gawk\n")
    out, todos = build_tool_deps(info, {}, set(), {}, load_build_tools())
    assert [(t["name"], t["sel"]) for t in out] == [("gawk", "unix")]
    assert todos == []
    recipe = generate_offline(
        "cabal-version: 3.0\nname: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
        "  build-tools: awk\n",
        "1",
        {},
    )[1]["recipe.yaml"]
    assert "- if: unix\n      then:\n        - gawk" in recipe
    assert "m2-gawk" in recipe


def test_runghc_osx_todo_only():
    out, todos = build_tool_deps(
        _tool_info("  build-tools: runghc\n"), {}, set(), {}, load_build_tools()
    )
    assert out == []
    assert len(todos) == 1
    assert todos[0].startswith("TODO: ghc on osx lacks runghc")
    assert "(osx)" in todos[0]


def test_per_platform_tool_combines_with_condition_selector():
    tools = {"foo": {"unix": "foo-unix", "non-unix": "foo-win", "osx": None}}
    cond = "  if os(linux) || os(windows)\n    build-tools: foo\n"
    out, _ = build_tool_deps(_tool_info(cond), {}, set(), {}, tools)
    assert sorted((t["name"], t["sel"]) for t in out) == [
        ("foo-unix", "linux"),
        ("foo-win", "win"),
    ]
    plain, _ = build_tool_deps(_tool_info("  build-tools: foo\n"), {}, set(), {}, tools)
    assert sorted((t["name"], t["sel"]) for t in plain) == [
        ("foo-unix", "unix"),
        ("foo-win", "win"),
    ]


def test_per_platform_tool_todo_marker_carries_selector():
    tools = {"foo": {"osx": "!todo: no foo on osx", "linux": "foo"}}
    cond = "  if os(osx) || os(windows)\n    build-tools: foo\n"
    out, todos = build_tool_deps(_tool_info(cond), {}, set(), {}, tools)
    assert out == []
    assert todos == ["TODO: no foo on osx (osx)"]
