# Contributing to python-libei

Everything here is about working *on* python-libei. For using it, see
[README.md](README.md); for how the pieces fit together, see
[docs/developers/architecture.md](docs/developers/architecture.md).

## Setting up

```sh
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
```

## Lint, types, tests

```sh
./scripts/pre-commit-test.sh
```

That is the gate — `scripts/pre-commit-test.sh` — and the only list of
commands worth keeping in your head: the commands of CI's `test` job (ruff
lint, ruff format, mypy, the tests under coverage, the coverage floor), in
CI's order and over CI's paths, with a pass/fail summary and a non-zero exit
when anything failed.

`--full` adds CI's `build` job so far as it is checkable here: the sdist and
wheel built into a temporary directory, `twine check --strict` over them, and
the tag-matches-the-packaged-version check when HEAD is a `v*` tag. An
interpreter without the build and twine packages reports SKIP, not a pass.
`-k NAME` narrows to the checks matching a name, `-v` streams output, `-q`
prints the summary only, `-x` stops at the first failure, and `--help` lists
them. It checks the working tree, not the index.

Run it with the dev extra installed in the interpreter it points at
(`PYTHON=...` to point it elsewhere). The two CI steps it deliberately leaves
out describe the runner rather than the tree: `pip install -e '.[dev]'` and
the apt packages.

It also reports which of libei/libeis/liboeffis that interpreter can load,
and the summary names every skip — the interesting part of a run against an
older libei, since a suite that ran with a third of its tests skipped is not
the same green as one that ran them all. `pytest -m integration` is still the
way to drive only the tests that negotiate with the real libraries.

Tests for a feature the installed libei is too old to provide skip themselves
by checking for the symbol before they negotiate anything —
`tests/conftest.py`'s `requires_symbol()`. Checking up front rather than
catching the failure matters: a capability an older library has never heard of
is accepted silently and simply yields no device, so a test that waited for
one would hang to its timeout instead of skipping.

## Testing against an old libei

CI runs the suite on Python 3.10–3.13 against Ubuntu's libei, which is 1.2.1 —
deliberately older than the 1.6.0 used for development, so the 1.0.0 core
floor and the version gates both get exercised on a real build rather than
only on paper. A weekly `libei-floor` job goes further, building 1.0.0, 1.1.0,
1.3.901 and 1.4.0 from source and running the suite against each — the
declared floor, and the two releases this package refuses, executed rather
than claimed — and `workflow_dispatch` triggers it on demand.

To reproduce either locally, build an old libei next to this checkout and
point the loader at it. Run all of this from the checkout; the build needs
meson, ninja, a C compiler, the libevdev and libsystemd development packages,
and Python's `jinja2` and `attrs`:

```sh
git clone --depth 1 --branch 1.2.1 \
    https://gitlab.freedesktop.org/libinput/libei.git ../libei-1.2.1
(cd ../libei-1.2.1 && meson setup build -Dtests=disabled \
    -Ddocumentation=[] --prefix="$PWD/prefix" --libdir=lib &&
    ninja -C build install)
LD_LIBRARY_PATH="$PWD/../libei-1.2.1/prefix/lib" pytest -q -rs
```

Expect passes plus skips, never failures or hangs. Check which library was
tested too, because a wrong path is not an error — the loader quietly falls
back to the system's libei. With the same `LD_LIBRARY_PATH`,
`python3 -c "from libei import ei; print(ei.installed_version())"` has to print
the version you built (a 1.3.901 prints as 1.4.0). `--libdir=lib` is there
because the default differs between distributions.

### Checking the bindings against the headers

`tests/test_abi.py` compares every binding with the upstream prototypes and
enums, but only when it can find the headers. Point `LIBEI_SOURCE_DIR` at an
upstream checkout or release tarball (the directory holding `meson.build`):

```sh
for v in 1.0.0 1.2.1 1.4.0 1.5.0 1.6.0; do
  curl -sL https://gitlab.freedesktop.org/libinput/libei/-/archive/$v/libei-$v.tar.gz | tar xz
  LIBEI_SOURCE_DIR=$PWD/libei-$v pytest tests/test_abi.py -q
done
```

A failure there means a wrong argument count or width, or a wrong enum value --
or a function declared without the `# libei X.Y+` marker on its `lib.function(`
line saying which release added it. Without the headers, only the check against
the installed libraries runs, and the rest skips.

A separate job installs the package with no native libraries at all and
imports it, which is the property the lazy loader exists to provide. What has
and has not been verified, and against which libei versions, is in
[docs/developers/verification.md](docs/developers/verification.md).

## Releasing

Versions are SemVer and live in five places. Each one is checked rather than
trusted, so a bump that misses one fails somewhere instead of shipping:

- `pyproject.toml` — what pip and the built artifacts use.
- `src/libei/__init__.py` — what a caller introspects, held to
  `pyproject.toml` by
  `tests/test_documentation_shape.py::test_version_is_declared_identically_in_both_places`.
- `README.md` and `docs/developers/verification.md` — both state it in prose,
  and `test_status_pages_name_the_current_version` fails if either stops
  naming the current one.
- **The release tag.** CI's `build` job reads the version back out of the
  built sdist — not out of the source — and fails the tag push when the two
  disagree, so a PyPI number is never spent on a tag describing a different
  tree.

A release is an annotated, `v`-prefixed tag. Pushing it is the whole of it;
PyPI is the only place a release is published, and no GitHub Release is cut:

```sh
git tag -a v0.2.0 -m "0.2.0"
git push origin v0.2.0
```

While the API is unfrozen, the pre-release signal lives in the version itself:
a PEP 440 suffix (`0.2.0a1`) keeps a plain `pip install python-libei` off it,
and a `0.x` version already says the API can move.

Publishing runs from CI on a `v*` tag using PyPI
[Trusted Publishing](https://docs.pypi.org/trusted-publishers/) (OIDC), so
there is no API token in repository secrets to leak or rotate. The `publish`
job in `ci.yml` handles it, uploading the artifacts the `build` job already
ran `twine check` over.

### The configuration outside this repository

That job depends on two pieces of configuration outside this repository, both
of which are in place as of `0.1.0`:

1. On pypi.org, a trusted publisher on the `python-libei` project: owner
   `ctrondlp`, repository `python-libei`, workflow `ci.yml`, environment
   `pypi`. It started life as a **pending** publisher — the flow for a project
   with no releases yet — and the first upload converted it into an ordinary
   project-level one, so a fresh project is the only case that needs the
   pending form again. Every field has to match the workflow exactly; a
   mismatch surfaces as a rejected credential at upload time, not when it is
   saved.
2. A GitHub environment named `pypi`, in the repository settings. A required
   reviewer on it makes each publish a deliberate approval rather than a side
   effect of pushing a tag.

PyPI filenames are immutable, so a bad upload can only be yanked and
superseded by a new version, never replaced — worth rehearsing anything
unusual on TestPyPI first (separate account, separate pending publisher, and
`repository-url: https://test.pypi.org/legacy/` on the publish step).
