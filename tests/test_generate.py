from pathlib import Path

import pytest

from hackage_conda.cabal import parse_cabal
from hackage_conda.cli import main, parse_spec
from hackage_conda.generate import render_package, stub_modules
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


def _no_comments(text):
    return [ln for ln in text.splitlines() if not ln.strip().startswith("#")]


def test_hashable_build_sh_is_byte_identical_to_hand_written():
    assert _hashable()["build.sh"] == (GOLDEN / "build.sh").read_text()


def test_hashable_recipe_matches_hand_written_modulo_comments():
    got = _no_comments(_hashable()["recipe.yaml"])
    want = _no_comments((GOLDEN / "recipe.yaml").read_text())
    assert got == want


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
        "  -f-non-blocking-ffi -f pkg-config -f-bundled-c-zlib \\\n"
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
