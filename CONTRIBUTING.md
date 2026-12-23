# Contributing to Gently

## Code quality toolchain

This project uses [ruff](https://docs.astral.sh/ruff/) for linting and formatting, and
[mypy](https://mypy-lang.org/) for type checking, enforced automatically before every
commit via [pre-commit](https://pre-commit.com/).

### First-time setup

Install the dev dependencies (includes ruff, mypy, and pre-commit):

```bash
uv sync
```

Then install the pre-commit hooks:

```bash
pre-commit install
```

From this point on, ruff runs on staged files and mypy runs across the whole
project whenever you `git commit`.

### Running manually

`just check` runs everything below and the two test suites (see the `justfile`;
`uv tool install rust-just` once).

To check all files at once (useful before opening a PR):

```bash
pre-commit run --all-files
```

Or run the tools directly:

```bash
ruff check .          # lint
ruff format .         # format in-place
```

### Keeping hooks up to date

To update hook versions to their latest releases:

```bash
pre-commit autoupdate
```

### Type checking

mypy runs two ways, and they can disagree:

- `mypy .` — no project dependencies installed. `[tool.mypy]` sets
  `ignore_missing_imports = true`, so third-party imports fall back to `Any`.
  This is the form the pre-commit hook runs.
- `uv run mypy .` — after `uv sync`, with the real packages present, so mypy
  checks their actual types and can surface mismatches the deps-less run cannot.

A green run of one says nothing about the other, so run `uv run mypy .` before
pushing if you touched code that uses a typed third-party library. New code must
type-clean under both.

### CI

`.github/workflows/lint.yml` is the source of truth for what gates a pull
request, and it changes — read it rather than trusting a summary here.
`pre-commit run --all-files` reproduces the ruff checks and the deps-less
`mypy .` locally, but **not** the deps-installed run; reproduce that with
`uv run mypy .` after `uv sync`.

The test suite gates a pull request too, on Linux and on Windows:
`uv run pytest -n auto` (every core; about a minute) and the JavaScript unit
tests (`node --test tests/js/<file>.test.mjs`, one file at a time). Run both
before pushing. CI reads its Python version from `.python-version`, the same
file `uv sync` reads, so the two cannot differ. The suite is expected to be fully green; a test that fails
only when run with the others is a bug in the tests, not a known failure.

## Rig checks

Features are built against the simulated rig and the tests, and meet the
microscope later. So a pull request that changes what the instrument does
adds or updates a file in `rig_checks/`: the essence of what has to be seen
on the real instrument, in a form a person at the rig, or the agent driving
it, can carry out. One file per feature, one to four checks, never a test
plan. A change that needs nothing from the rig gets no file; say so in the
pull request.

```yaml
# rig_checks/<slug>.yaml
feature: One line, as the pull request's title says it
pr: [123]
essence: >-
  What only the real instrument can show, and why the simulated rig and the
  tests cannot.
needs:
  rig: What must be on the rig (embryos, a strain, lasers on, nothing at all).
  time: 10 minutes
  risk: What it costs the sample (light dose, stage moves), or None.
checks:
  - id: lower-case-words
    do: |-
      1. The exact steps for a person in the page.
      2. ...
    ask: The sentence to type to the agent so that it performs the check. Optional.
    expect: What passing looks like, observable and specific.
    where: Where a wrong outcome shows (a log line, a file, the image).
```

Where you do not know what the hardware does, write the check as something
to observe and note, not as a claim. `awaits_pr: 123` marks a check written
ahead of a pull request that is still open; the pull request removes the
line. `tests/test_rig_checks.py` fails on a file that is malformed or empty.

Results are not in the repository: a result is true for one rig and one
build. They are appended to `<storage>/config/rig_checks.jsonl` with the
build that was running, through one function (`gently/harness/rig_checks.py`)
with three ways in:

- **Settings › Microscope › Rig checks**: the steps and expectation of each,
  and Passed / Failed / Skipped with a note.
- **The agent**: `list_rig_checks` and `record_rig_check`. "What still needs
  checking on the rig?" starts it.
- **`just rig-checks`** lists what is not yet passed;
  `just rig-checks record <slug>/<id> failed what was seen` records one. Like
  every recipe it reads the dev storage; at the rig, name the rig's:
  `just rig-checks --storage D:\Gently3`.

A check's state is its latest result. A pass stands across builds until the
check's own text changes, after which it reads `recheck`.

## Versions and releases

Feedback is only actionable if it names a build. Keep that true.

### The number

`1.0.12`: the version, and the number of merges into `development` since that
version began.

- **`1.0`** is `__version__` in `gently/_version.py`, the one place a person
  writes it. `pyproject.toml` derives it via `[tool.setuptools.dynamic]`;
  `tests/test_version_is_single_sourced.py` fails if a second copy appears.
- **`12`** nobody writes. `build_id()` counts the merges into `development`
  since the one that last changed `__version__`. That merge is `1.0.0`, each
  merged pull request after it is the next number, and the count starts again
  at 0 when the version changes. There is nothing to bump between releases.
- **`+local`** follows the number when the tree is not exactly one of those
  merges: uncommitted edits to tracked files, or a branch `development` does
  not have yet (the number is then where it branched off).

It appears on the launch gate footer (hover for the commit), on the Settings
page with the commit and its date, at `/openapi.json`, and in every
`session.yaml` as `gently_build` and `gently_commit`, so a session says what
code acquired it.

**Ask for the number from the launch gate in every bug report.** A report that
says `+local` did not come from a build anyone else has.

The count needs the history: a wheel, a copied folder or a shallow clone shows
the bare `1.0`. The microscope computers run from a full clone and `git pull`.

### Releases

A release is a new minor version: 1.0 becoming 1.1. Builds in between have
their number and nothing else; there are several a day, and a release of each
would bury the ones that mean something.

To release, change `__version__` in `gently/_version.py` in a pull request and
merge it. That merge is build `1.1.0`: `.github/workflows/release.yml` tags it
`v1.1.0` and creates the GitHub release, its notes the pull requests merged
since the last one. There is no other step, and nothing to run by hand. The
next merge is `1.1.1`.
