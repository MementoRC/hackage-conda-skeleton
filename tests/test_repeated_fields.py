from hackage_conda.cabal import parse_cabal
from hackage_conda.generate import _first_per_dir, _map_c_libs, render_package

CABAL = """\
name: foo
version: 1

{top}

library
  exposed-modules: Foo
  build-depends: base
  {lib}
"""


def _render(top: str, lib: str, c_libs: dict) -> str:
    info = parse_cabal(CABAL.format(top=top, lib=lib))
    return render_package(info, "1", "a" * 64, 0, "", c_libs, vendored={"zlib": ["zlib/a.c"]})[
        "build.sh"
    ]


def test_repeated_data_files_concatenate_so_vendored_dir_is_kept():
    sh = _render(
        "data-files: a.txt\ndata-files: zlib/x.dat", "pkgconfig-depends: zlib", {"zlib": "zlib"}
    )
    assert "zlib.unused" not in sh
    assert "# vendored zlib/ kept" in sh


def test_repeated_data_files_control_renames_without_reference():
    sh = _render(
        "data-files: a.txt\ndata-files: b.txt", "pkgconfig-depends: zlib", {"zlib": "zlib"}
    )
    assert "mv -- zlib zlib.unused\n" in sh


def test_repeated_extra_source_and_license_files_concatenate():
    info = parse_cabal(CABAL.format(top="license-file: A\nlicense-file: B", lib=""))
    assert info.license_files == ["A", "B"]


def test_quoted_extra_libraries_map_to_c_dep():
    info = parse_cabal(CABAL.format(top="", lib='extra-libraries: "z", "m"'))
    assert info.extra_libraries == ["z", "m"]
    assert _map_c_libs(info, {"z": "zlib", "m": ""})[0] == ["zlib"]


def test_quoted_pkgconfig_name_unquoted():
    info = parse_cabal(CABAL.format(top="", lib='pkgconfig-depends: "zlib" >= 1.2, "a\\x62\\&c"'))
    assert info.pkgconfig == ["zlib", "abc"]


def test_vendored_dir_renamed_once_for_two_packages():
    sh = _render(
        "", "pkgconfig-depends: zlib\n  extra-libraries: zli", {"zlib": "zlib", "zli": "zlib2"}
    )
    assert sh.count("mv -- zlib zlib.unused") == 1


def test_first_per_dir_keeps_order():
    assert _first_per_dir([("a", "x"), ("b", "y"), ("c", "x")]) == [("a", "x"), ("b", "y")]
