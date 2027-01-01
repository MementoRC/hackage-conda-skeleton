from pathlib import Path

from hackage_conda.cabal import normalise_repo, parse_cabal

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
    assert "not (flag(pkg-config))" in helper.condition


def test_normalise_repo():
    assert normalise_repo("git://github.com/a/b.git") == "https://github.com/a/b"
    assert normalise_repo("https://github.com/a/b/") == "https://github.com/a/b"
