# Filewright

Filewright is a local CLI (`fileorg`) and agent skill (`file-organize`) for
researchers and coding agents who need to find and compare experiment outputs.
Instead of searching date-stamped folders or keeping a separate path
spreadsheet, record the question and method once, then open each revision's
raw outputs and analysis from one directory.

Start with the [quickstart](#quickstart). If you use an agent, see
[SKILL.md](SKILL.md).

## Run the handoff demo

```sh
python3 examples/demo.py
```

No installation is needed. The demo creates two paths for experiments that
both have a file named `readings.csv`. It searches for the drift hypothesis,
checks it returned exactly one revision, then reads and verifies that revision's
CSV. A strict check validates the managed paths. The data are synthetic; the
demo only writes to a temporary directory.

## Install

From this checkout, on Unix with Python 3.9+ and a filesystem that supports
symlinks and file locks:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
```

This installs `fileorg`. Without installing, use
`python3 /path/to/filewright/scripts/fileorg.py` in place of `fileorg`.
To use the skill, place this checkout under the name `file-organize` in your
agent's local skills directory, or load [SKILL.md](SKILL.md) from this checkout.

## Quickstart

A paired sensor reading is 20.1; its reference is 20.0. Record why you're
collecting this pair, put the CSV in the raw-output slot, and find the revision
again by searching for its method.

```sh
project=$(mktemp -d)
(
  set -e
  cd "$project"
  fileorg init
  goal=$(fileorg purpose create calibration --title "Compare sensor readings")
  method=$(fileorg attempt create "$goal" baseline --hypothesis "A reference sensor reveals drift")
  rev=$(fileorg revision create "$method" paired --slot runs --slot analysis)
  printf 'sensor,reference\n20.1,20.0\n' > "work/$rev/runs/readings.csv"
  fileorg query drift
  cat "runs/$rev/readings.csv"
  fileorg check --strict
)
```

Observed output (the query prints the revision ID and its work path):

```text
Initialized organize.schema
001_calibration/01_baseline/01_paired	work/001_calibration/01_baseline/01_paired
sensor,reference
20.1,20.0
OK
```

The CSV was written through `work/$rev/runs` and read from its canonical
location. Put derived measurements in `work/$rev/analysis` as they become
available.

For another comparison using the same method, create a new revision. For the
same revision with a new artifact role, run
`fileorg revision add-slot "$rev" --slot logs`.

## Scope

Filewright searches the current project's records, not filenames or file
contents. It checks the managed paths and manifests, not the results inside
them. It does not submit jobs, manage tasks, or import legacy project indexes.
See the [layout guide](references/schema.md) for the slot names and paths.
