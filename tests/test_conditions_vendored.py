import io
import tarfile

import pytest

from hackage_conda.cabal import parse_cabal
from hackage_conda.conditions import CondError, condition_oses, os_selector
from hackage_conda.generate import render_package, resolve_flags
from hackage_conda.hackage import detect_vendored, vendored_from_tarball

ZLIB_COND = (
    "flag(bundled-c-zlib) || impl(ghcjs) || os(ghcjs) || arch(wasm32) "
    "|| (!flag(pkg-config) && os(windows))"
)
ALL = frozenset({"linux", "osx", "windows"})

ZLIB_NEW = """\
name: zlib
version: 0.7.1.1
homepage: http://github.com/haskell/zlib

flag pkg-config
  default: False
  manual: True

flag bundled-c-zlib
  default: True
  manual: True

flag non-blocking-ffi
  default: False
  manual: True

library
  exposed-modules: Codec.Compression.Zlib
  build-depends: base >= 4 && < 5
  if flag(bundled-c-zlib) || impl(ghcjs) || os(ghcjs) || arch(wasm32) || (!flag(pkg-config) && os(windows))
    build-depends: zlib-clib
  if flag(pkg-config)
    pkgconfig-depends: zlib
  else
    extra-libraries: z
  if flag(bundled-c-zlib)
    c-sources: cbits/crc32.c
"""


def test_zlib_clib_condition_false_when_system_zlib():
    flags = {"bundled-c-zlib": False, "pkg-config": True}
    assert condition_oses(ZLIB_COND, flags) == frozenset()


def test_zlib_clib_condition_true_when_bundled():
    assert condition_oses(ZLIB_COND, {"bundled-c-zlib": True, "pkg-config": False}) == ALL


def test_condition_platform_subset_and_selectors():
    flags = {"pkg-config": False, "bundled-c-zlib": False}
    oses = condition_oses("!flag(pkg-config) && os(windows)", flags)
    assert oses == {"windows"}
    assert os_selector(oses) == "win"
    assert os_selector(condition_oses("!(os(windows))", {})) == "unix"
    assert os_selector(condition_oses("os(osx) || os(darwin)", {})) == "osx"


def test_condition_misc_syntax():
    assert condition_oses("true", {}) == ALL
    assert condition_oses("false || !(true)", {}) == frozenset()
    assert condition_oses("impl(ghc >=9.0) && arch(x86_64) || arch(aarch64)", {}) == ALL
    assert condition_oses("impl(ghc < 9.0)", {}) == frozenset()


@pytest.mark.parametrize("bad", ["flag(nope)", "os(linux", "?", "flag(a) &&", "arch(x86_64)"])
def test_condition_errors(bad):
    with pytest.raises(CondError):
        condition_oses(bad, {"a": True})


def test_zlib_flags_auto_resolved():
    info = parse_cabal(ZLIB_NEW)
    vals = resolve_flags(info, {}, {"zlib": "zlib", "z": "zlib"})
    assert vals == {"pkg-config": True, "bundled-c-zlib": False, "non-blocking-ffi": False}
    forced = resolve_flags(info, {"flags": ["-f -pkg-config"]}, {"z": "zlib"})
    assert forced["pkg-config"] is False


@pytest.mark.parametrize(
    "arg", ["-f 'bundled-c-zlib -pkg-config'", '--flags="bundled-c-zlib -pkg-config"']
)
def test_grouped_flags_seen_by_resolution(arg):
    info = parse_cabal(ZLIB_NEW)
    vals = resolve_flags(info, {"flags": [arg]}, {"z": "zlib"})
    assert vals["bundled-c-zlib"] is True
    assert vals["pkg-config"] is False


def test_zlib_new_drops_clib_and_pins_manual_flags():
    info = parse_cabal(ZLIB_NEW)
    files = render_package(info, "0.7.1.1", "a" * 64, 0, "", {})
    recipe, sh = files["recipe.yaml"], files["build.sh"]
    assert "zlib-clib" not in recipe.replace("# conditional dep zlib-clib dropped", "")
    assert "# conditional dep zlib-clib dropped" in recipe
    assert "  homepage: https://github.com/haskell/zlib\n" in recipe
    assert (
        "  --package-db=clear --package-db=global \\\n"
        "  -f-bundled-c-zlib -f-non-blocking-ffi -f pkg-config \\\n"
    ) in sh
    assert "# cabal flags pinned explicitly" in sh
    configure_args = sh.split("./Setup configure")[1].split("--enable-library")[0]
    assert 'package-db="${DB}"' not in configure_args
    assert "TODO: review cabal flag" not in sh


def test_conditional_dep_kept_with_selector_when_partial():
    cabal = (
        "name: foo\nversion: 1\nlibrary\n  build-depends: base\n"
        "  if os(windows)\n    build-depends: win-helper\n"
        "  if flag(mystery)\n    build-depends: other\n"
    )
    info = parse_cabal(cabal)
    files = render_package(info, "1", "d" * 64, 0, "", {})
    recipe = files["recipe.yaml"]
    test_sh = files["testing/test_foo.sh"]
    assert 'if [[ "${IS_UNIX}" != 1 ]]; then\n  ls "${DB}"/win-helper-*.conf\nfi\n' in test_sh
    assert '\nls "${DB}"/other-*.conf\n' in test_sh
    assert "    - if: win\n      then:\n        - haskell-win-helper ==" in recipe
    assert "# TODO: conditional dep other (if flag(mystery))" in recipe
    assert "    - haskell-other ==" in recipe


def test_detect_vendored_license_and_banner():
    files = {
        "pkg/LICENSE": b"",
        "pkg/src/Foo.hs": b"",
        "pkg/xxHash-0.8.3/xxhash.h": b"/* xxHash - License: BSD 2-Clause */",
        "pkg/xxHash-0.8.3/other.txt": b"",
        "pkg/cbits/crc32.c": b"/* Copyright (C) Mark Adler */",
        "pkg/cbits/plain.c": b"int x;",
        "pkg/tests/Spec.hs": b"",
        "pkg/tests/LICENSE": b"",
    }
    stripped = {k.split("/", 1)[1]: v for k, v in files.items()}
    got = detect_vendored(stripped)
    assert got == {"xxHash-0.8.3": ["xxHash-0.8.3/xxhash.h"], "cbits": ["cbits/crc32.c"]}


def test_vendored_from_tarball_in_memory():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in {
            "zlib-0.6.3.0/zlib.cabal": b"name: zlib",
            "zlib-0.6.3.0/cbits/crc32.c": b"/* Copyright 1995 */",
        }.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    assert vendored_from_tarball(buf.getvalue()) == {"cbits": ["cbits/crc32.c"]}
    assert vendored_from_tarball(b"not a tarball") == {}


def test_vendored_todo_and_system_lib_rename():
    info = parse_cabal(ZLIB_NEW)
    vendored = {"cbits": ["cbits/crc32.c"], "xxHash-0.8.3": ["xxHash-0.8.3/xxhash.h"]}
    files = render_package(info, "0.7.1.1", "a" * 64, 0, "", {}, vendored=vendored)
    recipe, sh = files["recipe.yaml"], files["build.sh"]
    assert "# TODO: vendored C code, review license_file" in recipe
    assert "cbits/crc32.c, xxHash-0.8.3/xxhash.h" in recipe
    assert (
        "# vendored C zlib must not be used; rename so any accidental use fails\n"
        "mv -- cbits cbits.unused\n"
    ) in sh
    assert "xxHash-0.8.3.unused" not in sh


ZLIB_EXE_ONLY = """\
name: foo
version: 1
flag pkg-config
  default: False
  manual: True

library
  exposed-modules: Foo
  build-depends: base
  c-sources: zlib/compat.c
  include-dirs: zlib

executable foo-exe
  build-depends: base
  if flag(pkg-config)
    pkgconfig-depends: zlib
"""


def _render(cabal: str, vendored: dict[str, list[str]]) -> str:
    info = parse_cabal(cabal)
    return render_package(info, "1", "a" * 64, 0, "", {}, vendored=vendored)["build.sh"]


def test_vendored_dir_kept_when_library_still_references_it():
    sh = _render(ZLIB_EXE_ONLY, {"zlib": ["zlib/compat.c"]})
    assert "mv -- zlib zlib.unused" not in sh
    assert "# vendored zlib/ kept: a component still references paths under it\n" in sh


def test_vendored_dir_kept_for_conditional_refs():
    cabal = ZLIB_EXE_ONLY.replace(
        "  c-sources: zlib/compat.c\n  include-dirs: zlib\n",
        "  if os(windows)\n    cxx-sources: zlib/x.cc\n",
    )
    assert "zlib.unused" not in _render(cabal, {"zlib": ["zlib/x.cc"]})


def test_vendored_dir_renamed_when_ref_gated_by_pinned_automatic_flag():
    cabal = ZLIB_EXE_ONLY.replace(
        "  c-sources: zlib/compat.c\n  include-dirs: zlib\n",
        "  if flag(bundled)\n    c-sources: zlib/compat.c\n",
    ).replace("library", "flag bundled\n  default: False\n  manual: False\n\nlibrary", 1)
    sh = _render(cabal, {"zlib": ["zlib/compat.c"]})
    assert "-f-bundled" in sh
    assert "mv -- zlib zlib.unused\n" in sh


def test_vendored_dir_in_extra_source_files_only_is_renamed():
    cabal = ZLIB_EXE_ONLY.replace("  c-sources: zlib/compat.c\n  include-dirs: zlib\n", "").replace(
        "library", "extra-source-files: zlib/*.h\n\nlibrary"
    )
    assert "mv -- zlib zlib.unused\n" in _render(cabal, {"zlib": ["zlib/a.h"]})


@pytest.mark.parametrize(
    "top",
    [
        "data-files: zlib/*.txt",
        "data-dir: zlib\ndata-files: a.txt",
        "license-file: zlib/LICENSE",
    ],
)
def test_vendored_dir_kept_when_package_level_files_live_under_it(top):
    cabal = ZLIB_EXE_ONLY.replace("  c-sources: zlib/compat.c\n  include-dirs: zlib\n", "").replace(
        "library", f"{top}\n\nlibrary", 1
    )
    sh = _render(cabal, {"zlib": ["zlib/compat.c"]})
    assert "zlib.unused" not in sh
    assert "kept" in sh


def test_vendored_dir_in_extra_doc_files_only_is_renamed():
    cabal = ZLIB_EXE_ONLY.replace("  c-sources: zlib/compat.c\n  include-dirs: zlib\n", "").replace(
        "library", "extra-doc-files: zlib/README\n\nlibrary", 1
    )
    assert "mv -- zlib zlib.unused\n" in _render(cabal, {"zlib": ["zlib/a.h"]})


@pytest.mark.parametrize("field", ["hs-source-dirs", "js-sources", "extra-lib-dirs"])
def test_vendored_dir_kept_when_referenced_by_source_location_field(field):
    cabal = ZLIB_EXE_ONLY.replace(
        "  c-sources: zlib/compat.c\n  include-dirs: zlib\n", f"  {field}: zlib\n"
    )
    sh = _render(cabal, {"zlib": ["zlib/compat.c"]})
    assert "zlib.unused" not in sh
    assert "kept" in sh


def test_vendored_dir_renamed_when_no_reference_remains():
    cabal = ZLIB_EXE_ONLY.replace("  c-sources: zlib/compat.c\n  include-dirs: zlib\n", "")
    sh = _render(cabal, {"zlib": ["zlib/compat.c"]})
    assert "mv -- zlib zlib.unused\n" in sh
    assert "kept" not in sh


def test_patches_prevent_vendored_rename():
    cabal = ZLIB_EXE_ONLY.replace("  c-sources: zlib/compat.c\n  include-dirs: zlib\n", "")
    info = parse_cabal(cabal, prune=False)
    files = render_package(
        info, "1", "a" * 64, 0, "", {"patches": ["p.patch"]}, vendored={"zlib": ["zlib/compat.c"]}
    )
    assert "zlib.unused" not in files["build.sh"]


def test_no_vendored_means_no_rename():
    info = parse_cabal(ZLIB_NEW)
    sh = render_package(info, "0.7.1.1", "a" * 64, 0, "", {})["build.sh"]
    assert "cbits.unused" not in sh
