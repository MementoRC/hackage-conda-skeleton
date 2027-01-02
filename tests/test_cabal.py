from pathlib import Path

import pytest

from hackage_conda.cabal import normalise_repo, parse_cabal
from hackage_conda.conditions import OSES, condition_oses
from hackage_conda.generate import render_package

FIX = Path(__file__).parent / "fixtures"


def _deps(info):
    return {d.name: d for d in info.deps}


def test_hashable_fields():
    info = parse_cabal((FIX / "hashable.cabal").read_text())
    assert info.name == "hashable"
    assert info.version == "1.5.1.0"
    assert info.synopsis == "A class for types that can be converted to a hash value"
    assert info.license == "BSD-3-Clause"
    assert info.license_files == ["LICENSE"]
    assert info.homepage == "https://github.com/haskell-unordered-containers/hashable"
    assert info.repository == "https://github.com/haskell-unordered-containers/hashable"
    assert info.exposed_modules[0] == "Data.Hashable"
    assert info.description.endswith("converted to a hash value.")
    assert "Second paragraph" not in info.description


def test_hashable_deps_leading_commas_common_and_conditional():
    info = parse_cabal((FIX / "hashable.cabal").read_text())
    deps = _deps(info)
    # base and deepseq come from the imported common stanza
    assert set(deps) == {
        "base", "deepseq", "bytestring", "containers", "filepath",
        "ghc-prim", "os-string", "text", "ghc-bignum",
    }  # fmt: skip
    assert deps["text"].constraint.startswith(">=1.2.3.0")
    assert deps["text"].condition is None
    assert deps["ghc-bignum"].condition == "impl(ghc >=9.0)"


def test_description_skips_leading_separator():
    info = parse_cabal((FIX / "sublib.cabal").read_text())
    assert info.description.startswith("Fixture for @sublib@")
    assert "Second paragraph" not in info.description


def test_sublibrary_usage_direct_and_transitive():
    info = parse_cabal((FIX / "sublib.cabal").read_text())
    used = {s.name: s.used for s in info.sublibraries}
    assert used == {"internal-helper": True, "deep-helper": True, "benchmarks-O2": False}


def test_used_sublibrary_deps_included_unused_excluded():
    info = parse_cabal((FIX / "sublib.cabal").read_text())
    assert set(_deps(info)) == {"base", "prim-dep", "helper-dep", "deep-dep"}
    bench = next(s for s in info.sublibraries if s.name == "benchmarks-O2")
    assert [d.name for d in bench.deps] == ["base", "random", "tasty"]


def test_sublibrary_keyword_is_case_insensitive():
    text = (
        (FIX / "sublib.cabal").read_text().replace("library benchmarks-O2", "Library benchmarks-O2")
    )
    info = parse_cabal(text)
    assert {s.name: s.used for s in info.sublibraries}["benchmarks-O2"] is False


def test_nested_common_imports_expanded():
    text = (
        "name: n\nversion: 1\n\n"
        "common a\n  build-depends: dep-a\n\n"
        "common b\n  import: a\n  build-depends: dep-b\n\n"
        "library\n  import: b\n  build-depends: base\n"
    )
    assert set(_deps(parse_cabal(text))) == {"base", "dep-a", "dep-b"}


def test_common_import_cycle_terminates():
    text = (
        "name: n\nversion: 1\n\ncommon a\n  import: b\n  build-depends: dep-a\n\n"
        "common b\n  import: a\n  build-depends: dep-b\n\nlibrary\n  import: a\n"
    )
    assert set(_deps(parse_cabal(text))) == {"dep-a", "dep-b"}


def test_used_sublibrary_native_metadata_collected():
    text = (
        "name: n\nversion: 1\n\nlibrary\n  build-depends: n:sub\n\n"
        "library sub\n  pkgconfig-depends: libfoo >= 1\n  extra-libraries: foo\n"
        "library unused\n  pkgconfig-depends: libbar\n  extra-libraries: bar\n"
    )
    info = parse_cabal(text)
    assert info.pkgconfig == ["libfoo"]
    assert info.extra_libraries == ["foo"]


def test_unsafe_sublibrary_name_is_never_stripped():
    text = "name: n\nversion: 1\n\nlibrary\n  build-depends: base\n\nlibrary a'b$(id)\n  build-depends: base\n"
    info = parse_cabal(text)
    assert [(s.name, s.used) for s in info.sublibraries] == [("a'b$(id)", True)]


def _cond_of(body: str) -> dict[str, str | None]:
    text = f"name: n\nversion: 1\n\nlibrary\n  build-depends: base\n{body}"
    return {d.name: d.condition for d in parse_cabal(text).deps}


def test_nested_conditions_are_parenthesised():
    conds = _cond_of(
        "  if flag(a) || flag(b)\n    if flag(c)\n      build-depends: dep-x\n"
        "    build-depends: dep-y\n"
    )
    assert conds["dep-x"] == "(flag(a) || flag(b)) && (flag(c))"
    assert conds["dep-y"] == "flag(a) || flag(b)"
    # `||` keeps its scope: false when c is false, whatever a and b are
    flags = {"a": True, "b": False, "c": False}
    assert condition_oses(conds["dep-x"], flags) == frozenset()


def test_if_elif_else_chain():
    conds = _cond_of(
        "  if flag(a)\n    build-depends: da\n"
        "  elif flag(b)\n    build-depends: db\n"
        "  else\n    build-depends: dc\n"
    )
    assert conds["da"] == "flag(a)"
    assert conds["db"] == "(flag(b)) && !(flag(a))"
    assert conds["dc"] == "!((flag(a)) || (flag(b)))"
    flags = {"a": False, "b": False}
    assert condition_oses(conds["dc"], flags) == frozenset(OSES)
    assert condition_oses(conds["db"], {"a": False, "b": True}) == frozenset(OSES)
    assert condition_oses(conds["dc"], {"a": False, "b": True}) == frozenset()


def test_else_if_chain():
    conds = _cond_of(
        "  if flag(a)\n    build-depends: da\n"
        "  else if flag(b)\n    build-depends: db\n"
        "  else if flag(c)\n    build-depends: dc\n"
        "  else\n    build-depends: dd\n"
    )
    assert conds["db"] == "(flag(b)) && !(flag(a))"
    assert conds["dc"] == "(flag(c)) && !((flag(a)) || (flag(b)))"
    assert conds["dd"] == "!((flag(a)) || (flag(b)) || (flag(c)))"


def test_trailing_comments_in_predicates_are_ignored():
    conds = _cond_of(
        "  if impl(ghc >= 9.10) -- GHC 9.10+\n    build-depends: da\n"
        "  elif flag(b) --c\n    build-depends: db\n"
        "  else if flag(foo--bar)--x\n    build-depends: dc\n"
        "  else -- none\n    build-depends: dd\n"
    )
    assert conds["da"] == "impl(ghc >= 9.10)"
    assert conds["db"] == "(flag(b)) && !(impl(ghc >= 9.10))"
    # `--` inside an identifier is kept; after `)` it starts a comment
    assert conds["dc"] == "(flag(foo--bar)) && !((impl(ghc >= 9.10)) || (flag(b)))"
    assert conds["dd"] == "!((impl(ghc >= 9.10)) || (flag(b)) || (flag(foo--bar)))"


def test_chains_do_not_leak_between_nested_blocks():
    conds = _cond_of(
        "  if flag(a)\n    if flag(b)\n      build-depends: d1\n    else\n      build-depends: d2\n"
        "  else\n    build-depends: d3\n"
    )
    assert conds["d2"] == "(flag(a)) && (!(flag(b)))"
    assert conds["d3"] == "!(flag(a))"


def test_sublibrary_brace_group_marks_all_used():
    text = (
        "name: n\nversion: 1\n\nlibrary\n  build-depends: base, n:{a, b}\n\n"
        "library a\n  build-depends: dep-a\nlibrary b\n  build-depends: dep-b\n"
        "library c\n  build-depends: dep-c\n"
    )
    info = parse_cabal(text)
    assert {s.name: s.used for s in info.sublibraries} == {"a": True, "b": True, "c": False}
    assert set(_deps(info)) == {"base", "dep-a", "dep-b"}


def test_external_qualified_dep_is_not_taken_for_local_sublibrary():
    # from cabal-version 3.4 a bare package name never refers to an internal sublibrary
    text = (
        "cabal-version: 3.4\nname: n\nversion: 1\n\n"
        "library\n  build-depends: base, other:lib, other:{x, y}\n\n"
        "library other\n  build-depends: dep-o\n"
    )
    info = parse_cabal(text)
    assert set(_deps(info)) == {"base", "other"}
    assert {s.name: s.used for s in info.sublibraries} == {"other": False}


def test_executable_sublibrary_is_a_root_but_benchmark_and_test_are_not():
    text = (
        "name: n\nversion: 1\n\nlibrary\n  build-depends: base\n\n"
        "library exe-helper\n  build-depends: dep-e\n"
        "library bench-helper\n  build-depends: dep-b\n"
        "library test-helper\n  build-depends: dep-t\n\n"
        "executable tool\n  build-depends: base, n:exe-helper\n\n"
        "benchmark bm\n  build-depends: base, n:bench-helper\n\n"
        "test-suite ts\n  build-depends: base, n:test-helper\n"
    )
    info = parse_cabal(text)
    used = {s.name: s.used for s in info.sublibraries}
    assert used == {"exe-helper": True, "bench-helper": False, "test-helper": False}
    assert set(_deps(info)) == {"base", "dep-e"}


def test_executable_and_foreign_own_deps_and_native_metadata_collected():
    text = (
        "name: n\nversion: 1\n\nlibrary\n  build-depends: base\n\n"
        "library helper\n  build-depends: dep-h\n\n"
        "executable tool\n  build-depends: base, n:helper, optparse-applicative\n"
        "  pkgconfig-depends: libexe >= 1\n  extra-libraries: exelib\n\n"
        "foreign-library nfl\n  type: native-shared\n  build-depends: base, ffi-dep\n"
    )
    info = parse_cabal(text)
    assert set(_deps(info)) == {"base", "dep-h", "optparse-applicative", "ffi-dep"}
    assert info.pkgconfig == ["libexe"]
    assert info.extra_libraries == ["exelib"]


def test_foreign_library_sublibrary_is_a_root():
    text = (
        "name: n\nversion: 1\n\nlibrary\n  build-depends: base\n\n"
        "library ffi-helper\n  build-depends: dep-f\n"
        "library unused-helper\n  build-depends: dep-u\n\n"
        "foreign-library nfl\n  type: native-shared\n  build-depends: base, n:ffi-helper\n"
    )
    info = parse_cabal(text)
    used = {s.name: s.used for s in info.sublibraries}
    assert used == {"ffi-helper": True, "unused-helper": False}


def test_quoted_flag_name_is_unquoted_and_lowercased():
    text = 'name: n\nversion: 1\n\nflag "Foo-Bar"\n  default: False\n\nlibrary\n  build-depends: base\n'
    info = parse_cabal(text)
    assert [(f.name, f.default) for f in info.flags] == [("foo-bar", False)]


@pytest.mark.parametrize(
    "stanza",
    [
        "flag foo { default: False }",
        "flag foo\n{\ndefault: False\n}",
        "library {\n  build-depends: base\n}",
    ],
)
def test_brace_layout_sections_raise(stanza):
    with pytest.raises(ValueError, match="brace"):
        parse_cabal(f"name: n\nversion: 1\n\n{stanza}\n")


def test_braces_in_field_values_and_comments_are_fine():
    text = (
        "name: n\nversion: 1\n\nlibrary\n  build-depends: base, n:{a,b}\n\n"
        "executable tool -- {note}\n  -- {comment}\n  build-depends: base\n"
    )
    assert parse_cabal(text).name == "n"


def test_braces_in_description_code_example_are_fine():
    text = (
        "name: n\nversion: 1\ndescription:\n  Example:\n  .\n  data Foo = Foo {\n"
        "    x :: Int\n  }\n  .\n  done\n\nlibrary\n  build-depends: base\n"
    )
    assert parse_cabal(text).name == "n"


@pytest.mark.parametrize(
    "body",
    [
        "  if flag(x) {\n    buildable: False\n  }",
        "  if flag(x)\n    buildable: False\n  else {\n    buildable: True\n  }",
        "  default: { True }",
        "  {",
    ],
)
def test_brace_anywhere_in_layout_raises(body):
    with pytest.raises(ValueError, match="brace-delimited"):
        parse_cabal(f"name: n\nversion: 1\n\nlibrary\n  build-depends: base\n{body}\n")


def test_repeated_buildable_last_value_wins():
    text = (
        "name: n\nversion: 1\n\nlibrary\n  build-depends: base\n\n"
        "executable tool\n  build-depends: base, exe-dep\n  buildable: False\n  buildable: True\n"
    )
    assert "exe-dep" in _deps(parse_cabal(text))
    text = text.replace(
        "buildable: False\n  buildable: True", "buildable: True\n  buildable: False"
    )
    assert "exe-dep" not in _deps(parse_cabal(text))


def test_repeated_buildable_in_conditional_branch_last_wins():
    text = (
        "name: n\nversion: 1\n\nflag exe\n  default: False\n  manual: True\n\n"
        "library\n  build-depends: base\n\n"
        "executable tool\n  build-depends: base, exe-dep\n  if !flag(exe)\n"
        "    buildable: False\n    buildable: True\n"
    )
    assert "exe-dep" in _deps(parse_cabal(text))


def test_separate_branches_combine_buildable_with_and():
    text = (
        "name: n\nversion: 1\n\nflag exe\n  default: False\n  manual: True\n\n"
        "library\n  build-depends: base\n\n"
        "executable tool\n  build-depends: base, exe-dep\n"
        "  if !flag(exe)\n    buildable: False\n  if !flag(exe)\n    buildable: True\n"
    )
    assert "exe-dep" not in _deps(parse_cabal(text))


def test_common_stanza_buildable_combines_with_executable_buildable():
    text = (
        "name: n\nversion: 1\n\ncommon off\n  buildable: False\n\n"
        "library\n  build-depends: base\n\n"
        "executable tool\n  import: off\n  build-depends: base, exe-dep\n  buildable: True\n"
    )
    assert "exe-dep" not in _deps(parse_cabal(text))


def test_brace_in_quoted_section_argument_is_fine():
    text = 'name: n\nversion: 1\n\ncommon "example{opts}"\n  ghc-options: -Wall\n\nlibrary\n  build-depends: base\n'
    assert parse_cabal(text).name == "n"
    text = text.replace('"example{opts}"', '"tool}"').replace("common", "executable")
    assert parse_cabal(text).name == "n"


def test_quoted_common_names_with_spaces_are_distinct_whole_tokens():
    text = (
        'name: n\nversion: 1\n\ncommon "shared {a}"\n  build-depends: dep-a\n\n'
        'common "shared {b}"\n  build-depends: dep-b\n\n'
        'library\n  import: "shared {b}"\n'
    )
    assert list(_deps(parse_cabal(text))) == ["dep-b"]


def test_impl_false_dep_kept_when_patches_present():
    from hackage_conda.generate import select_deps

    text = (
        "name: n\nversion: 1\n\nlibrary\n  build-depends: base\n"
        "  if impl(ghc < 9)\n    build-depends: old-dep\n"
        "  if os(plan9)\n    build-depends: plan-dep\n"
    )
    info = parse_cabal(text)
    plain = [d.name for d in select_deps(info, {}, {"base"}, {})]
    assert "old-dep" not in plain
    patched = [d.name for d in select_deps(info, {"patches": ["fix.patch"]}, {"base"}, {})]
    assert "old-dep" in patched
    assert "plan-dep" not in patched


def test_nbsp_indented_description_continuation():
    nb = "\u00a0\u00a0"
    text = (
        f"name: n\nversion: 1\ndescription:\n{nb}Example:\n{nb}data Foo = Foo {{\n{nb}{nb}x :: Int\n"
        f"{nb}}}\n{nb}done\nhomepage: http://x\n\nlibrary\n  build-depends: base\n"
    )
    info = parse_cabal(text)
    assert info.description == "Example: data Foo = Foo { x :: Int } done"
    assert info.homepage == "http://x"


def test_double_dash_in_top_level_field_values_is_literal():
    text = (
        "name: n\nversion: 1\nlicense-file: LICENSE)--NOTICE\nsynopsis: a --b\n\n"
        "library\n  build-depends: base\n"
    )
    info = parse_cabal(text)
    assert info.license_files == ["LICENSE)--NOTICE"]
    assert info.synopsis == "a --b"


def test_data_files_and_license_files_are_source_refs_but_not_extra_source_files():
    text = (
        "name: n\nversion: 1\nlicense-file: lic/LICENSE\ndata-dir: share\n"
        "data-files: a.txt, docs/*.html\nextra-source-files: src/x.h\nextra-doc-files: doc/R.md\n\n"
        "library\n  build-depends: base\n"
    )
    refs = [p for p, _ in parse_cabal(text).source_refs]
    assert "share/a.txt" in refs
    assert "share/docs/*.html" in refs
    assert "lic/LICENSE" in refs
    assert not any(r.startswith(("src/", "doc/")) for r in refs)


def test_quoted_paths_are_single_items():
    text = (
        'name: n\nversion: 1\n\nlibrary\n  build-depends: base\n  c-sources: "zlib source/a.c", b.c c.c\n'
        '  hs-source-dirs: "my src"\n'
    )
    refs = [p for p, _ in parse_cabal(text).source_refs]
    assert refs == ["zlib source/a.c", "b.c", "c.c", "my src"]


_PRUNE_TEXT = (
    "name: n\nversion: 1\n\nflag exe\n  default: False\n  manual: True\n\n"
    "library\n  build-depends: base\n\n"
    "executable tool\n  build-depends: base, exe-dep\n  if !flag(exe)\n    buildable: False\n"
)


def test_prune_disabled_keeps_every_component_but_pins_flags():
    info = parse_cabal(_PRUNE_TEXT, prune=False)
    assert "exe-dep" in _deps(info)
    assert info.pruned_flags == {}
    assert [f.name for f in info.flags] == ["exe"]


def test_patches_in_overrides_disable_pruning():
    from hackage_conda.generate import generate_offline

    info, files = generate_offline(_PRUNE_TEXT, "1", {"patches": ["fix.patch"]})
    assert "exe-dep" in _deps(info)
    assert "-f-exe" in files["build.sh"]
    info, _ = generate_offline(_PRUNE_TEXT, "1", {})
    assert "exe-dep" not in _deps(info)


_EXE_FLAG = (
    "name: n\nversion: 1\n\nflag exe\n  default: False\n  manual: True\n\n"
    "library\n  build-depends: base\n\n"
    "library helper\n  build-depends: dep-h\n\n"
    "executable tool\n  build-depends: base, n:helper, exe-dep\n  pkgconfig-depends: libexe\n"
    "  extra-libraries: exelib\n  if !flag(exe)\n    buildable: False\n"
)


def test_executable_non_buildable_under_flag_default_contributes_nothing():
    info = parse_cabal(_EXE_FLAG)
    assert set(_deps(info)) == {"base"}
    assert info.pkgconfig == []
    assert info.extra_libraries == []
    assert {s.name: s.used for s in info.sublibraries} == {"helper": False}


def test_executable_buildable_when_flag_is_on():
    info = parse_cabal(_EXE_FLAG, [("exe", True)])
    assert set(_deps(info)) == {"base", "exe-dep", "dep-h"}
    assert info.pkgconfig == ["libexe"]
    assert info.extra_libraries == ["exelib"]
    assert {s.name: s.used for s in info.sublibraries} == {"helper": True}


def test_unconditionally_non_buildable_executable_is_dropped():
    text = (
        "name: n\nversion: 1\n\nlibrary\n  build-depends: base\n\n"
        "executable tool\n  build-depends: base, exe-dep\n  buildable: False\n\n"
        "foreign-library nfl\n  type: native-shared\n  build-depends: ffi-dep\n  buildable: false\n"
    )
    assert set(_deps(parse_cabal(text))) == {"base"}


def test_os_conditional_non_buildable_keeps_component_with_selector():
    text = (
        "name: n\nversion: 1\n\nlibrary\n  build-depends: base\n\n"
        "executable tool\n  build-depends: base, exe-dep\n  if os(windows)\n    buildable: False\n"
    )
    assert "exe-dep" in _deps(parse_cabal(text))


def _exe_text(flag_stanza: str, guard: str) -> str:
    return (
        f"name: n\nversion: 1\n\n{flag_stanza}library\n  build-depends: base\n\n"
        f"executable tool\n  build-depends: base, exe-dep\n{guard}"
    )


def test_manual_flag_default_disables_component_pruned():
    flag = "flag exe\n  default: False\n  manual: True\n\n"
    info = parse_cabal(_exe_text(flag, "  if !flag(exe)\n    buildable: False\n"))
    assert "exe-dep" not in _deps(info)
    assert info.pruned_flags == {"exe": False}


def test_automatic_flag_default_disables_component_pruned():
    flag = "flag exe\n  default: False\n\n"
    info = parse_cabal(_exe_text(flag, "  if !flag(exe)\n    buildable: False\n"))
    assert "exe-dep" not in _deps(info)
    assert info.pruned_flags == {"exe": False}
    info = parse_cabal(_exe_text(flag, "  if !flag(exe)\n    buildable: False\n"), [("exe", True)])
    assert "exe-dep" in _deps(info)


def test_impl_non_buildable_kept():
    info = parse_cabal(_exe_text("", "  if impl(ghc >= 1)\n    buildable: False\n"))
    assert "exe-dep" in _deps(info)


def test_manual_flag_mixed_with_os_kept():
    flag = "flag exe\n  default: False\n  manual: True\n\n"
    info = parse_cabal(_exe_text(flag, "  if !flag(exe) && os(windows)\n    buildable: False\n"))
    assert "exe-dep" in _deps(info)


def test_override_enabling_manual_flag_executable_kept_with_deps():
    flag = "flag exe\n  default: False\n  manual: True\n\n"
    text = _exe_text(flag, "  if !flag(exe)\n    buildable: False\n")
    info = parse_cabal(text, [("exe", True)])
    assert "exe-dep" in _deps(info)
    assert info.pruned_flags == {}


def test_render_rejects_override_that_contradicts_parse_time_pruning():
    flag = "flag exe\n  default: False\n  manual: True\n\n"
    info = parse_cabal(_exe_text(flag, "  if !flag(exe)\n    buildable: False\n"))
    with pytest.raises(ValueError, match="same overrides"):
        render_package(info, "1", "s", None, "r", {"flags": ["-f exe"]}, boot=set(), c_libs={})


def test_c_lib_flippable_flag_keeps_component_and_renders():
    flag = "flag pkg-config\n  default: False\n  manual: True\n\n"
    text = _exe_text(flag, "  if !flag(pkg-config)\n    buildable: False\n")
    text = text.replace(
        "library\n  build-depends: base\n",
        "library\n  build-depends: base\n  extra-libraries: z\n",
        1,
    )
    info = parse_cabal(text)
    assert info.pruned_flags == {}
    out = render_package(info, "1", "s", None, "r", {}, boot=set(), c_libs={"z": "zlib"})
    assert "-f pkg-config" in out["build.sh"]


def test_render_accepts_repeated_overrides_ending_at_parse_time_value():
    flag = "flag exe\n  default: False\n  manual: True\n\n"
    info = parse_cabal(_exe_text(flag, "  if !flag(exe)\n    buildable: False\n"))
    out = render_package(
        info, "1", "s", None, "r", {"flags": ["-f exe", "-f -exe"]}, boot=set(), c_libs={}
    )
    assert out


_SUB = (
    "name: n\nversion: 1\n\nflag extra\n  default: False\n\n"
    "library\n  build-depends: base, n:helper\n\n"
    "library helper\n  build-depends: base\n  if flag(extra)\n    build-depends: flag-dep\n"
    "  if os(windows)\n    build-depends: win-dep\n"
)


def test_sublibrary_conditional_deps_keep_their_conditions():
    deps = _deps(parse_cabal(_SUB))
    assert deps["flag-dep"].condition == "flag(extra)"
    assert deps["win-dep"].condition == "os(windows)"
    sub = parse_cabal(_SUB).sublibraries[0]
    assert {d.name: d.condition for d in sub.deps}["win-dep"] == "os(windows)"


def test_sublibrary_conditional_deps_resolve_to_selectors_and_flags():
    def recipe(ov):
        return render_package(parse_cabal(_SUB), "1", "d" * 64, 0, "", ov, boot={"base"})[
            "recipe.yaml"
        ]

    off = recipe({})
    assert "haskell-flag-dep" not in off
    assert "haskell-win-dep" in off
    assert "- haskell-win-dep" in off
    assert "if: win" in off
    on = recipe({"flags": ["-f extra"]})
    assert "haskell-flag-dep" in on


def test_sublibrary_modules_excluded_from_default_imports():
    info = parse_cabal((FIX / "sublib.cabal").read_text())
    assert info.exposed_modules == ["Data.Sublib"]
    assert info.unconditional_modules == ["Data.Sublib"]


def test_flags():
    info = parse_cabal((FIX / "hashable.cabal").read_text())
    flags = {f.name: f for f in info.flags}
    assert set(flags) == {"arch-native", "random-initial-seed"}
    assert flags["arch-native"].manual is True
    assert flags["arch-native"].default is False


def test_async_commas_and_license_mapping():
    info = parse_cabal((FIX / "async.cabal").read_text())
    assert [d.name for d in info.deps] == ["base", "unordered-containers", "hashable", "stm"]
    assert info.license == "BSD-3-Clause"
    assert info.repository == "https://github.com/simonmar/async"


def test_zlib_pkgconfig_extra_libs_and_nested_conditions():
    info = parse_cabal((FIX / "zlib.cabal").read_text())
    assert info.pkgconfig == ["zlib"]
    assert info.extra_libraries == ["z"]
    assert info.exposed_modules == ["Codec.Compression.GZip", "Codec.Compression.Zlib"]
    helper = _deps(info)["unknown-win-helper"]
    assert helper.condition is not None
    assert "os(windows)" in helper.condition
    assert "!(flag(pkg-config))" in helper.condition


def test_normalise_repo():
    assert normalise_repo("git://github.com/a/b.git") == "https://github.com/a/b"
    assert normalise_repo("https://github.com/a/b/") == "https://github.com/a/b"
