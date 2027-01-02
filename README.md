# hackage-conda-skeleton

Generates conda-forge v1 recipes (`recipe.yaml`, `build.sh`, `testing/`) for
Hackage packages in the per-package `haskell-<name>` style (ghc 9.10.3,
shared + vanilla libs, relocatable package db under `lib/haskell`).

The templates are derived from the hand-written haskell-{async,hashable,ram,
random,split,splitmix,th-abstraction,th-compat,unordered-containers,zlib}
recipes. The output is a first draft: read the human-review list below.

## Usage

    pixi run gen hashable -o out                 # latest version
    pixi run gen hashable==1.5.1.0 -o out
    pixi run gen zlib -o out --overrides zlib.overrides.yaml
    pixi run gen hashable==1.5.1.0 -o out --offline-cabal hashable.cabal

Without pixi: `PYTHONPATH=src python -m hackage_conda <spec> [-o OUTDIR]`, or
install the package and run `hackage2conda`.

Output: `OUTDIR/haskell-<name>/{recipe.yaml,build.sh,testing/test_<name>.sh,testing/Main.hs}`.

What it does:

- Latest version from `/package/<name>/preferred`; sha256 of the tarball is
  computed by downloading it.
- Cabal revision: the recipe ALWAYS gets a second `source:` entry, Hackage's
  latest-revision URL `/package/<name>-<ver>/<name>.cabal` (saved as
  `hackage-revision/<name>.cabal`; Hackage serves revision 0 if the package was
  never revised), and build.sh copies it over `<name>.cabal`, as in
  haskell-zlib and haskell-random. Always emitting it means a bot bump to a
  version that has revisions cannot miss them. Its sha256 is computed from the
  fetched .cabal. `/package/<name>-<ver>/revisions/` gives the highest number
  N, which only appears in a comment. The URL has no revision number so the
  conda-forge bot can bump `version` and re-hash it; there is no
  `cabal_revision` in the recipe context, script env or overrides.
  Trade-off: if Hackage revises that version later, a rebuild fails loudly on
  the sha256 mismatch; refresh the sha256.
  The .cabal that is parsed is the latest revision.
- Dependencies from the library stanza: ghc 9.10.3 boot packages
  (`src/hackage_conda/data/ghc_9_10_3_boot.txt`) are dropped; every other one
  becomes `haskell-<dep> ==${{ <dep>_version }}` in host AND run (directly
  linked deps must be in run, overlinking). The dep version is the latest on
  Hackage, or `dep_versions` from the overrides, or `"TODO"`.
- C libraries (`pkgconfig-depends`, `extra-libraries`) via
  `src/hackage_conda/data/c_libs.yaml`; unknown ones give `# TODO: map C dep <x>`.
- `--offline-cabal FILE` skips all network access; sha256 values become
  all-zero placeholders marked TODO.

## Overrides file

Optional YAML, one per package. Keys: `flags`, `flags_comment`, `extra_host`,
`extra_run`, `pkgconf`, `patches`, `license`, `license_file`, `summary`,
`description`, `homepage`, `repository`, `maintainers`, `skip_non_unix`,
`pre_build`, `dep_versions`, `drop_deps` (library deps only), `drop_tools` (build tools only), and
`test: {main_hs, expected_output, packages, check_body}`. See
`tests/fixtures/*.overrides.yaml` for examples (hashable, zlib).

## Human review required

- C dependency mapping (conda package names, pkgconf vs extra-lib).
- Cabal flags: resolved from cabal defaults, then pkg-config on / `bundled-c-*`
  off when a C lib is mapped, then `flags:`. Every declared flag (automatic
  and manual) is pinned with `-f` in build.sh to its resolved value (override
  over default); a `flags:` override replaces the generated list. Automatic
  flags with a definite value are pruned like manual ones; packages with
  override patches are not pruned.
- Bundled code and its licenses (`license_file`, e.g. hashable's xxHash;
  flagged by a TODO in `about`), and vendored copies of a mapped C lib, which
  are renamed in build.sh (zlib's `cbits`).
- Conditional dependencies: evaluated against the resolved flags; false
  everywhere = dropped, partial = conda selector, unparseable = TODO in host.
  Patches (the generator
  lists patch paths but does not create patch files). `patches:` are attached to
  the revised `.cabal` source, so they must target that file; the generator
  does not patch other package source files.
- `testing/Main.hs`: the default is a stub that imports every unconditional
  exposed module (skipping `Internal` ones; none are imported if no module
  qualifies) and prints `<name>: import ok`. Replace it with a real exercise of
  the API and update the expected lines in the test script (or use
  `test.main_hs` / `test.expected_output`).
- Non-unix: the generated build.sh and tests carry the non-unix branches
  verbatim from the hand-written recipes; they have only been exercised by
  those. Use `skip_non_unix: true` where a package cannot build there.
- about: description is the first paragraph of the cabal description.
- Maintainers default to `MementoRC`.

## Not covered by the templates

- haskell-splitmix and haskell-random style tests that need a custom check
  (seeded output, `nm` check for undefined `getentropy`, extra `binutils`
  test requirement and `IS_LINUX` env).
- Packages whose test script has no output check (zlib, th-abstraction): the
  generated script always checks output lines.

## Next steps

- cf-scripts: add a Hackage source so the bot can open version-update PRs
  for these feedstocks.
- Test the RawURL bot path against a generated recipe.
- ghc in global pinning (the exact `ghc ==9.10.3` pin is repeated in every
  recipe until it lives in conda-forge-pinning).
- Verify the revisions JSON shape on a real package (the parser accepts a list
  of `{"number": n}` objects, or bare ints, or `{"revisions": [...]}`).

## Tests

    pixi run test

All tests run offline (Hackage access is injected; fixtures are hand-written
cabal files, not real Hackage content). `tests/fixtures/golden/hashable/`
holds copies of the real hashable build.sh and recipe.yaml.

## Development

    pixi run -e ci quality     # ruff check, ruff format --check, mypy
    pixi run -e ci test        # pytest with coverage
    pixi run -e py311 test     # tests on Python 3.11
    pixi run -e py312 test     # tests on Python 3.12

CI uses the ci-framework reusable workflow pinned at v5.7.0. It runs the
test matrix in the `py311`/`py312` environments and quality checks in `ci`.

Branch flow: `feat/*` -> `development` -> `main`, always via pull request.
PRs to `main` must come from `development` in this repository (not a fork).

## Releases

Versions follow `project.version` in `pyproject.toml`; bump it in the
`development` -> `main` PR. Release by pushing tag `vX.Y.Z` on `main`; the
Release workflow is triggered only by that tag push (no manual dispatch), and a
tag ruleset restricts who may push `v*` tags. The workflow checks the tag
against `pyproject.toml` and `__version__`, and that the commit is on `main`.
Release notes are generated from merged PR titles.

## License

MIT, see LICENSE.
