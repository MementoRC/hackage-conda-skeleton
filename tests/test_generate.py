import shutil
import subprocess
from pathlib import Path

import pytest

from hackage_conda.cabal import parse_cabal
from hackage_conda.cli import main, parse_spec
from hackage_conda.generate import (
    parse_flag_overrides,
    render_package,
    resolve_flags,
    stub_modules,
)
from hackage_conda.overrides import load_overrides

FIX = Path(__file__).parent / "fixtures"
GOLDEN = FIX / "golden" / "hashable"
HASHABLE_SHA = "ed0b7c10ce92c9ffe45420dadc38c6d39db486ff3633ff13567cc9f75f79b112"


def _hashable():
    info = parse_cabal((FIX / "hashable.cabal").read_text())
    ov = load_overrides(FIX / "hashable.overrides.yaml")
    return render_package(info, "1.5.1.0", HASHABLE_SHA, 0, "d" * 64, ov)


def _zlib():
    info = parse_cabal((FIX / "zlib.cabal").read_text())
    ov = load_overrides(FIX / "zlib.overrides.yaml")
    return render_package(info, "0.6.3.0", "a" * 64, 5, "b" * 64, ov)


def _async():
    info = parse_cabal((FIX / "async.cabal").read_text())
    ov = {"dep_versions": {"unordered-containers": "0.2.21.1", "hashable": "1.5.1.0"}}
    return render_package(info, "2.2.6", "c" * 64, 0, "", ov)


def test_online_version_lookup_covers_deps_kept_by_patches():
    from hackage_conda.generate import _parse_for_overrides, _resolve_dep_versions

    text = (
        "name: n\nversion: 1\n\nflag x\n  default: False\n  manual: True\n\n"
        "library\n  build-depends: base\n  if flag(x)\n    build-depends: extra-dep\n"
    )

    class Stub:
        def latest_version(self, name):
            return "9.9"

    ov = {"patches": ["p.patch"]}
    info = _parse_for_overrides(text, ov)
    assert _resolve_dep_versions(info, ov, Stub()) == {"extra-dep": "9.9"}
    info = _parse_for_overrides(text, {})
    assert _resolve_dep_versions(info, {}, Stub()) == {}


def test_patches_still_drop_deps_impossible_on_every_target():
    from hackage_conda.generate import select_deps

    text = (
        "name: n\nversion: 1\n\nflag x\n  default: False\n  manual: True\n\n"
        "library\n  build-depends: base\n"
        "  if os(freebsd)\n    build-depends: bsd-only\n"
        "  if flag(x) && os(freebsd)\n    build-depends: bsd-flag\n"
        "  if flag(x)\n    build-depends: flag-dep\n"
        "  if os(windows)\n    build-depends: win-dep\n"
    )
    ov = {"patches": ["p.patch"]}
    info = _parse_for_overrides_text(text, ov)
    names = {d.name for d in select_deps(info, ov, {"base"}, resolve_flags(info, ov, {}))}
    assert names == {"flag-dep", "win-dep"}
    files = render_package(info, "1", "a" * 64, 0, "", ov, boot={"base"}, c_libs={})
    assert "haskell-bsd-only" not in files["recipe.yaml"]
    assert "haskell-win-dep" in files["recipe.yaml"]


def _parse_for_overrides_text(text, ov):
    from hackage_conda.generate import _parse_for_overrides

    return _parse_for_overrides(text, ov)


def _no_comments(text):
    return [ln for ln in text.splitlines() if not ln.strip().startswith("#")]


def test_hashable_build_sh_is_byte_identical_to_hand_written():
    assert _hashable()["build.sh"] == (GOLDEN / "build.sh").read_text()


def test_hashable_recipe_matches_hand_written_modulo_comments():
    got = _no_comments(_hashable()["recipe.yaml"])
    want = _no_comments((GOLDEN / "recipe.yaml").read_text())
    assert got == want


def _sublib():
    info = parse_cabal((FIX / "sublib.cabal").read_text())
    return render_package(info, "0.1.0.0", "e" * 64, 0, "f" * 64, {}, boot={"base"})


def test_description_leading_separator_and_haddock_stripped():
    recipe = _sublib()["recipe.yaml"]
    assert "TODO: describe" not in recipe
    assert (
        "Fixture for sublib and Data.Sublib, see helper and the docs or https://example.org."
        in " ".join(ln.strip() for ln in recipe.splitlines())
    )
    assert "Second paragraph" not in recipe


def test_unused_sublibrary_is_stripped_in_build_sh():
    sh = _sublib()["build.sh"]
    assert (
        "# drop sublibrary benchmarks-O2: not needed by the library or executables"
        " (needs base, random, tasty)" in sh
    )
    assert '$2 == "benchmarks-O2"' in sh
    assert sh.index("cp hackage-revision/sublib.cabal") < sh.index("# drop sublibrary")
    assert "drop sublibrary internal-helper" not in sh
    assert "drop sublibrary deep-helper" not in sh


@pytest.mark.skipif(shutil.which("awk") is None, reason="awk not available")
@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_generated_awk_strips_only_unused_stanza(tmp_path, eol):
    sh = _sublib()["build.sh"]
    cmd = next(ln for ln in sh.splitlines() if ln.startswith("awk ") and "benchmarks-O2" in ln)
    cmd = cmd.split(" || ")[0]
    (tmp_path / "sublib.cabal").write_bytes(
        (FIX / "sublib.cabal").read_text().replace("\n", eol).encode()
    )
    subprocess.run(["bash", "-c", cmd], cwd=tmp_path, capture_output=True, text=True, check=True)
    out = (tmp_path / "sublib.cabal.tmp").read_text()
    assert "library benchmarks-O2" not in out
    assert "Data.Sublib.Bench" not in out
    assert "tasty" not in out
    for kept in (
        "library internal-helper",
        "library deep-helper",
        "benchmark bench",
        "Data.Sublib.Deep",
    ):
        assert kept in out


def test_strip_awk_normalises_crlf():
    assert 'awk \'{ sub(/\\r$/, "") } /^[^ \\t]/' in _sublib()["build.sh"]


def test_crlf_cabal_still_parses_sublibraries():
    text = (FIX / "sublib.cabal").read_text().replace("\n", "\r\n")
    info = parse_cabal(text)
    assert {s.name: s.used for s in info.sublibraries} == {
        "internal-helper": True, "deep-helper": True, "benchmarks-O2": False,
    }  # fmt: skip
    assert {d.name for d in info.deps} == {"base", "prim-dep", "helper-dep", "deep-dep"}


def test_sublibrary_deps_in_recipe():
    recipe = _sublib()["recipe.yaml"]
    for used in ("haskell-prim-dep", "haskell-helper-dep", "haskell-deep-dep"):
        assert used in recipe
    for unused in ("haskell-random", "haskell-tasty", "haskell-criterion"):
        assert unused not in recipe


def test_hashable_has_no_sublibrary_strip():
    assert "drop sublibrary" not in _hashable()["build.sh"]


def test_hashable_file_set():
    assert set(_hashable()) == {
        "recipe.yaml", "build.sh", "testing/test_hashable.sh", "testing/Main.hs",
    }  # fmt: skip


def test_hashable_test_script_expectations():
    sh = _hashable()["testing/test_hashable.sh"]
    assert "grep -qx 'int-stable=True' \"$1\"" in sh
    assert "-eq 5 ]]" in sh
    assert "-package hashable -package os-string -package text Main.hs" in sh


def test_stub_main_when_no_override():
    info = parse_cabal((FIX / "async.cabal").read_text())
    files = render_package(info, "2.2.6", "c" * 64, 0, "", {})
    main_hs = files["testing/Main.hs"]
    imports = [ln for ln in main_hs.splitlines() if ln.startswith("import ")]
    assert imports
    assert all(ln.startswith("import qualified ") and ln.endswith(" ()") for ln in imports)
    assert imports[0] == "import qualified Control.Concurrent.Async ()"
    assert not any("Internal" in ln for ln in imports)
    assert 'main = putStrLn "async: import ok"' in main_hs
    assert "TODO" not in main_hs
    assert "grep -qx 'async: import ok' \"$1\"" in files["testing/test_async.sh"]
    assert "-eq 1 ]]" in files["testing/test_async.sh"]


def test_main_hs_override_emitted_verbatim():
    info = parse_cabal((FIX / "async.cabal").read_text())
    ov = {"test": {"main_hs": "main :: IO ()\nmain = pure ()"}}
    files = render_package(info, "2.2.6", "c" * 64, 0, "", ov)
    assert files["testing/Main.hs"] == "main :: IO ()\nmain = pure ()\n"


def test_stub_main_no_imports_when_no_public_module():
    cabal = (
        "name: foo\nversion: 1\nlibrary\n  build-depends: base\n"
        "  exposed-modules: Foo.Internal, Foo.Internal.Types\n"
        "  if os(windows)\n    exposed-modules: Foo.Win\n"
    )
    info = parse_cabal(cabal)
    main_hs = render_package(info, "1", "d" * 64, 0, "", {})["testing/Main.hs"]
    # an explicit Prelude import would hide putStrLn
    assert not [ln for ln in main_hs.splitlines() if ln.startswith("import ")]
    assert "main = putStrLn" in main_hs


def test_stub_modules_internal_is_exact_component():
    cabal = (
        "name: foo\nversion: 1\nlibrary\n  build-depends: base\n"
        "  exposed-modules: Foo.Internalized, MyNotInternal, Internal.Foo, Foo.Internal\n"
    )
    assert stub_modules(parse_cabal(cabal)) == ["Foo.Internalized", "MyNotInternal"]


def test_common_stanza_import_keeps_condition():
    cabal = (
        "name: foo\nversion: 1\ncommon c\n  exposed-modules: Foo.Win\n"
        "library\n  build-depends: base\n  exposed-modules: Foo\n"
        "  if os(windows)\n    import: c\n"
    )
    info = parse_cabal(cabal)
    assert info.unconditional_modules == ["Foo"]
    assert "Foo.Win" in info.exposed_modules


def test_zlib_c_dep_and_cabal_revision():
    files = _zlib()
    recipe = files["recipe.yaml"]
    assert "    - pkgconf\n" in recipe
    assert recipe.count("    - zlib\n") == 2  # host and run
    assert "    sha256: " + "b" * 64 in recipe
    assert "target_directory: hackage-revision" in recipe
    assert "    file_name: ${{ hs_name }}.cabal\n" in recipe
    assert "no C library to link" not in recipe
    # conditional dep that is false everywhere is dropped, with a comment naming it
    assert "# conditional dep unknown-win-helper dropped" in recipe
    assert "    - haskell-unknown-win-helper" not in recipe


def test_revised_recipe_uses_latest_revision_url_without_cabal_revision():
    recipe = _zlib()["recipe.yaml"]
    assert (
        "  - url: https://hackage.haskell.org/package/${{ hs_name }}-${{ version }}/"
        "${{ hs_name }}.cabal\n"
    ) in recipe
    assert "revision 5 at generation time" in recipe
    assert "/revision/" not in recipe
    assert "cabal_revision" not in recipe
    assert "CABAL_REVISION" not in recipe


def test_unrevised_recipe_still_has_cabal_source():
    files = _hashable()
    recipe = files["recipe.yaml"]
    assert "${{ hs_name }}.cabal\n    sha256: " + "d" * 64 in recipe
    assert "target_directory: hackage-revision" in recipe
    assert "cp hackage-revision/hashable.cabal hashable.cabal\n" in files["build.sh"]


def test_zlib_build_sh_revision_prebuild_and_c_flags():
    sh = _zlib()["build.sh"]
    assert sh.startswith(
        "set -euxo pipefail\n\n"
        "# vendored C zlib must not be used; rename so any accidental use fails\n"
        "mv cbits cbits.unused\n\nif [[ "
    )
    assert "cp hackage-revision/zlib.cabal zlib.cabal\n" in sh
    assert (
        "  --package-db=clear --package-db=global \\\n"
        "  -f-bundled-c-zlib -f-non-blocking-ffi -f pkg-config \\\n"
        '  --extra-include-dirs="${PREFIX_ROOT}/include" \\\n'
    ) in sh
    assert "-f-non-blocking-ffi" in sh
    assert "./Setup register --gen-pkg-config=zlib.conf\n" in sh


def test_async_haskell_deps_in_host_and_run():
    files = _async()
    recipe = files["recipe.yaml"]
    assert '  unordered_containers_version: "0.2.21.1"\n' in recipe
    assert '  hashable_version: "1.5.1.0"\n' in recipe
    dep_lines = (
        "    - haskell-unordered-containers ==${{ unordered_containers_version }}\n"
        "    - haskell-hashable ==${{ hashable_version }}\n"
        "    - ghc ==${{ ghc_version }}\n"
    )
    assert recipe.count(dep_lines) == 2  # host and run
    assert "# base and stm are ghc boot packages, no C library to link" in recipe
    sh = files["build.sh"]
    assert (
        "# haskell-unordered-containers and haskell-hashable (host deps) registered their confs here;"
        in sh
    )
    assert '--package-db=clear --package-db=global --package-db="${DB}" \\\n' in sh
    assert 'ghc-pkg recache --package-db="${DB}"\n' in sh
    test_sh = files["testing/test_async.sh"]
    assert "# one shared db: holds the async, unordered-containers and hashable confs" in test_sh
    assert 'ls "${DB}"/unordered-containers-*.conf\n' in test_sh
    assert 'ls "${DB}"/hashable-*.conf\n' in test_sh


def test_unknown_c_lib_gets_todo_comment():
    info = parse_cabal(
        "name: foo\nversion: 1\nlibrary\n  build-depends: base\n  extra-libraries: frobnicate, m\n"
    )
    recipe = render_package(info, "1", "d" * 64, 0, "", {})["recipe.yaml"]
    assert "# TODO: map C dep frobnicate" in recipe
    assert "TODO: map C dep m" not in recipe


def test_overrides_patches_skip_and_unknown_key(tmp_path):
    info = parse_cabal((FIX / "async.cabal").read_text())
    ov = {"patches": ["patches/0001-x.patch"], "skip_non_unix": True, "extra_run": ["libfoo"]}
    recipe = render_package(info, "2.2.6", "c" * 64, 0, "", ov)["recipe.yaml"]
    assert "    patches:\n      - patches/0001-x.patch\n" in recipe
    assert "  skip:\n    - win\n" in recipe
    assert "    - libfoo\n" in recipe
    bad = tmp_path / "bad.yaml"
    bad.write_text("nonsense: 1\n")
    with pytest.raises(ValueError, match="unknown override keys"):
        load_overrides(bad)


def test_patches_apply_after_revision_copy():
    info = parse_cabal((FIX / "async.cabal").read_text())
    ov = {"patches": ["patches/0001-x.patch", "patches/0002-y.patch"]}
    files = render_package(info, "2.2.6", "c" * 64, 0, "", ov)
    recipe = files["recipe.yaml"]
    tarball, revision = recipe.split("  - url: ")[1:]
    # patches ride on the revision source, which is fetched last, so the revision cannot clobber them
    assert "patches:" not in tarball
    assert "patches:\n      - patches/0001-x.patch\n      - patches/0002-y.patch\n" in revision
    assert "target_directory" not in revision
    assert "cp hackage-revision" not in files["build.sh"]


def test_no_patches_keeps_revision_copy_layout():
    info = parse_cabal((FIX / "async.cabal").read_text())
    files = render_package(info, "2.2.6", "c" * 64, 0, "", {})
    assert "patches:" not in files["recipe.yaml"]
    assert "target_directory: hackage-revision" in files["recipe.yaml"]
    assert "cp hackage-revision/async.cabal async.cabal\n" in files["build.sh"]


@pytest.mark.parametrize(
    "name",
    ["a b", "a;id", "a$(id)", "a'b", "-a", "a.b", "a\nb", "", "foo-", "foo--bar", "a-1", "123"],
)
def test_invalid_package_name_rejected(name):
    info = parse_cabal("name: foo\nversion: 1\nlibrary\n  build-depends: base\n")
    info.name = name
    with pytest.raises(ValueError, match="invalid cabal package name"):
        render_package(info, "1", "d" * 64, 0, "", {})


def test_invalid_version_rejected():
    info = parse_cabal("name: foo\nversion: 1\nlibrary\n  build-depends: base\n")
    with pytest.raises(ValueError, match="invalid package version"):
        render_package(info, "1; id", "d" * 64, 0, "", {})


@pytest.mark.parametrize(
    ("flag", "token"),
    [
        ("-f x;id", "x;id"),
        ("-f$(id)", r"\$\(id\)"),
        ("-f 'a b;c'", "b;c"),
        ("-f", "no flag names"),
        ("--x", "--x"),
        ("--flags=a,b", "a,b"),
        ("-f a +", "'\\+'"),
    ],
)
def test_invalid_flag_override_rejected(flag, token):
    info = parse_cabal("name: foo\nversion: 1\nlibrary\n  build-depends: base\n")
    with pytest.raises(ValueError, match=f"invalid cabal flag.*{token}"):
        render_package(info, "1", "d" * 64, 0, "", {"flags": [flag]})


@pytest.mark.parametrize("flag", [123, None, ["-f a"]])
def test_non_string_flag_override_rejected_with_value_error(flag):
    info = parse_cabal("name: foo\nversion: 1\nlibrary\n  build-depends: base\n")
    with pytest.raises(ValueError, match="invalid cabal flag argument"):
        render_package(info, "1", "d" * 64, 0, "", {"flags": [flag]})


@pytest.mark.parametrize("name", ["foo", "foo-bar", "a1-b2", "base64-bytestring", "x-2y"])
def test_valid_package_name_accepted(name):
    info = parse_cabal("name: foo\nversion: 1\nlibrary\n  build-depends: base\n")
    info.name = name
    render_package(info, "1", "d" * 64, 0, "", {})


def _flag_lines(sh):
    """All emitted configure lines that carry -f flag arguments."""
    return [ln for ln in sh.splitlines() if ln.startswith("  -f")]


def test_valid_flag_forms_render_canonically():
    info = parse_cabal("name: foo\nversion: 1\nlibrary\n  build-depends: base\n")
    ov = {"flags": ["-f-a_b", "-f c-d", "-f+e", "-f -g"]}
    sh = render_package(info, "1", "d" * 64, 0, "", ov)["build.sh"]
    assert _flag_lines(sh) == ["  -f-a_b -f c-d -f e -f-g \\"]


@pytest.mark.parametrize(
    "flags",
    [
        ["-f 'debug -feature'"],
        ['-f "debug -feature"'],
        ['--flags="debug -feature"'],
        ["--flags=debug -feature"],
        ["-f debug", "-f-feature"],
        ["-f +debug -feature"],
    ],
)
def test_grouped_flag_forms_parse_and_render(flags):
    assert parse_flag_overrides(flags) == [("debug", True), ("feature", False)]
    info = parse_cabal("name: foo\nversion: 1\nlibrary\n  build-depends: base\n")
    sh = render_package(info, "1", "d" * 64, 0, "", {"flags": flags})["build.sh"]
    assert _flag_lines(sh) == ["  -f debug -f-feature \\"]


def test_single_flag_forms():
    assert parse_flag_overrides(["--flags=a", "-fb", "-f-c", "-f +d"]) == [
        ("a", True),
        ("b", True),
        ("c", False),
        ("d", True),
    ]


def test_mixed_case_group_normalised_and_drives_condition():
    assert parse_flag_overrides(["-f 'DEBUG -FEATURE'"]) == [("debug", True), ("feature", False)]
    info = parse_cabal(
        "name: foo\nversion: 1\nflag debug\n  default: False\n"
        "library\n  build-depends: base\n  if flag(debug)\n    build-depends: dbgdep\n"
    )
    ov = {"flags": ["-f 'DEBUG -FEATURE'"]}
    assert resolve_flags(info, ov, {}) == {"debug": True}
    sh = render_package(info, "1", "d" * 64, 0, "", ov)
    assert _flag_lines(sh["build.sh"]) == ["  -f debug -f-feature \\"]
    assert "    - haskell-dbgdep" in sh["recipe.yaml"]
    assert "# conditional dep dbgdep dropped" not in sh["recipe.yaml"]


def test_mixed_case_cabal_flag_declaration_lowercased():
    info = parse_cabal(
        "name: foo\nversion: 1\nflag Debug\n  default: False\n  manual: True\n"
        "library\n  build-depends: base\n  if flag(DEBUG)\n    build-depends: dbgdep\n"
    )
    assert [f.name for f in info.flags] == ["debug"]
    assert resolve_flags(info, {"flags": ["-f dEbUg"]}, {}) == {"debug": True}
    on = render_package(info, "1", "d" * 64, 0, "", {"flags": ["-f dEbUg"]})
    assert "    - haskell-dbgdep" in on["recipe.yaml"]
    assert "# conditional dep dbgdep dropped" not in on["recipe.yaml"]
    off = render_package(info, "1", "d" * 64, 0, "", {})
    assert "    - haskell-dbgdep" not in off["recipe.yaml"]
    assert _flag_lines(off["build.sh"]) == ["  -f-debug \\"]


@pytest.mark.parametrize("tok", ["+-feature", "-+feature", "--feature", "+", "-", "++a"])
def test_malformed_flag_token_rejected(tok):
    with pytest.raises(ValueError, match="invalid cabal flag token"):
        parse_flag_overrides([f"-f a {tok}"])


def test_vendored_dir_names_are_shell_quoted():
    info = parse_cabal(
        "name: foo\nversion: 1\nlibrary\n  build-depends: base\n  extra-libraries: z\n"
    )
    vendored = {"zlib dir;$(id)\nx": ["zlib dir;$(id)\nx/a.c"]}
    files = render_package(info, "1", "d" * 64, 0, "", {}, vendored=vendored)
    assert "mv -- 'zlib dir;$(id)\nx' 'zlib dir;$(id)\nx.unused'\n" in files["build.sh"]
    comment = next(ln for ln in files["recipe.yaml"].splitlines() if "vendored C code" in ln)
    assert "zlib dir;$(id)\\nx" in comment  # newline escaped, comment stays on one line


def test_parse_spec():
    assert parse_spec("hashable") == ("hashable", None)
    assert parse_spec("hashable==1.5.1.0") == ("hashable", "1.5.1.0")


def test_cli_offline_writes_files(tmp_path):
    rc = main(
        [
            "hashable==1.5.1.0",
            "-o", str(tmp_path),
            "--overrides", str(FIX / "hashable.overrides.yaml"),
            "--offline-cabal", str(FIX / "hashable.cabal"),
        ]
    )  # fmt: skip
    assert rc == 0
    root = tmp_path / "haskell-hashable"
    assert (root / "recipe.yaml").is_file()
    assert (root / "build.sh").read_text() == (GOLDEN / "build.sh").read_text()
    assert (root / "testing" / "test_hashable.sh").is_file()
    assert (root / "testing" / "Main.hs").is_file()
    assert "TODO: fill in sha256" in (root / "recipe.yaml").read_text()
