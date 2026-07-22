# fileorg schema reference

## Contents

- Model and project files
- Schema and operation-history storage
- Purpose, attempt, and revision records
- CLI-generated manifests
- Taskmaster coupling
- Commands and Markdown story export
- Strict validation

## Model

`fileorg` manages paths through this hierarchy:

```text
purpose -> attempt -> revision -> slot
```

- `purpose`: stable goal.
- `attempt`: one strategy for the goal.
- `revision`: one trial/debug/fix/aggregate/publish/adopt step inside an attempt.
- `slot`: fixed file class selected only when one revision needs it.

Slot roots are fixed:

```json
{
  "inputs": "inputs",
  "config": "config",
  "runs": "runs",
  "analysis": "analysis",
  "logs": "logs",
  "scratch": "scratch",
  "publish": "publish"
}
```

The CLI assigns numeric prefixes. Users provide only base slugs:

```text
purpose  = 001_final_evidence
attempt  = 01_linkage_cst_relax
revision = 02_debug_atom_names
```

Do not include numeric prefixes in CLI slug arguments.

## Project files

`organize.schema` is the project-local JSON truth source. `AGENTS.md` stores the
file-organize notice. `work/<purpose>/<attempt>/<revision>/manifest.json` is a
CLI-generated view of one revision. Agents must not write or edit manifests by
hand.

## Schema shape

```json
{
  "schema_version": 2,
  "project_root": "/abs/project",
  "model": ["purpose", "attempt", "revision", "slot"],
  "slots": {
    "inputs": "inputs",
    "config": "config",
    "runs": "runs",
    "analysis": "analysis",
    "logs": "logs",
    "scratch": "scratch",
    "publish": "publish"
  },
  "work_root": "work",
  "archive_root": "archive/fileorg",
  "legacy_roots": {},
  "purposes": {},
  "attempts": {},
  "revisions": {},
  "operations": []
}
```

## Operation history storage

Use exactly one operation-history representation per schema:

- **Embedded:** `operations` is an array in `organize.schema` (the default).
- **Compact:** replace `operations` with a non-negative integer `operation_count`, and store exactly that many JSON-object records in root-level `organize.operations.jsonl`.

The representations are mutually exclusive. Every record, in either representation, must have contiguous IDs `op-000001`, `op-000002`, and so on; malformed JSONL, non-object records, ID gaps, and count mismatches make the schema invalid. The JSONL sidecar is required only for compact schemas.

Every operation also requires string `timestamp` and `operation` fields. For a
recognized semantic operation, each field is type-checked when present:

| Operation | String fields | String-array fields |
|---|---|---|
| `purpose_create` | `purpose`, `title`, `description` | — |
| `attempt_create` | `purpose`, `attempt`, `hypothesis` | — |
| `revision_create` | `revision`, `type`, `reason`, `action` | `slots`, `parents` |
| `status` | `entity`, `status`, `reason`, `result` | — |
| `taskmaster_attach` | `revision`, `task_dir`, `shape` | — |
| `adopt` | `revision`, `slot`, `source`, `path`, `mode`, `reason`, `adopted_at` | — |

Fields are optional only for compatibility with older schema-v2 records.
Unknown operation names remain valid and preserved for forward compatibility,
but Markdown export ignores them. A recognized field with the wrong type makes
the schema invalid instead of being stringified into the story.

Every command holds the same cross-process lock at
`archive/fileorg/.fileorg.lock` until it finishes: mutating commands take an
exclusive lock and read-only commands take a shared lock. This keeps compact
readers from observing the interval between a sidecar append and schema
replacement. Compact commits append and fsync the sidecar before atomically
replacing the schema. If schema commit fails, fileorg restores the exact prior
schema and sidecar bytes; a rollback failure is reported as an error and
requires manual recovery from those files. Commands that regenerate a work
view also restore the exact prior manifest/README bytes and remove paths they
created. Failed adoption removes a new link/copy or moves a transferred source
back to its original path before cleaning newly materialized paths.

Operation IDs define the authoritative event order even when timestamps are
equal. New semantic operations retain the narrative details needed by Markdown
export:

- `purpose_create`: title and description;
- `attempt_create`: hypothesis;
- `revision_create`: reason, action when supplied, selected slots, and parents;
- `status`: entity, new status, reason, and explicit result when supplied;
- `taskmaster_attach`: revision, task directory, and shape;
- `adopt`: revision, slot, source/path, mode, and reason.

Older schema-v2 operations may omit these added details. Export joins such
events to their entity records and marks information that still cannot be
recovered as not recorded; it does not invent narrative content.

New narrative CLI scalars are single-line values. `purpose create` title and
description, `attempt create` hypothesis, `revision create` reason/action,
`status` reason/result, and `adopt` reason reject either CR or LF before any
schema or managed-path mutation. Existing schema-v2 values containing line
breaks remain readable and are normalized only in Markdown output.

## Purpose record

```json
{
  "id": "001_final_evidence",
  "number": 1,
  "slug": "final_evidence",
  "title": "Final manuscript evidence",
  "description": "",
  "status": "active",
  "created_at": "2026-06-30T00:00:00+00:00",
  "updated_at": "2026-06-30T00:00:00+00:00",
  "attempt_ids": ["001_final_evidence/01_linkage_cst_relax"]
}
```

Allowed statuses: `active`, `accepted`, `abandoned`, `published`, `archived`.

## Attempt record

```json
{
  "id": "001_final_evidence/01_linkage_cst_relax",
  "purpose": "001_final_evidence",
  "number": 1,
  "slug": "linkage_cst_relax",
  "hypothesis": "Use Rosetta constraints to preserve linkage geometry",
  "status": "active",
  "created_at": "2026-06-30T00:00:00+00:00",
  "updated_at": "2026-06-30T00:00:00+00:00",
  "revision_ids": ["001_final_evidence/01_linkage_cst_relax/01_initial_trial"]
}
```

Allowed statuses: `active`, `accepted`, `abandoned`, `superseded`, `archived`.

## Revision record

```json
{
  "id": "001_final_evidence/01_linkage_cst_relax/01_initial_trial",
  "purpose": "001_final_evidence",
  "attempt": "01_linkage_cst_relax",
  "attempt_id": "001_final_evidence/01_linkage_cst_relax",
  "number": 1,
  "slug": "initial_trial",
  "type": "trial",
  "status": "planned",
  "reason": "Test whether linkage constraints preserve geometry",
  "action": "Run constrained relaxation",
  "result": null,
  "slots": {
    "config": "config/001_final_evidence/01_linkage_cst_relax/01_initial_trial",
    "runs": "runs/001_final_evidence/01_linkage_cst_relax/01_initial_trial",
    "analysis": "analysis/001_final_evidence/01_linkage_cst_relax/01_initial_trial"
  },
  "work_path": "work/001_final_evidence/01_linkage_cst_relax/01_initial_trial",
  "parents": [],
  "adopted": [],
  "taskmaster": null
}
```

With explicit `--slot` values, only those slots are present in `slots`;
unselected slot directories and work links do not exist. The compatibility
form with no `--slot` retains all seven slots. `reason` records Why, `action`
records the short human-facing How, and `result` remains `null` until an
observed outcome is explicitly submitted. Compatibility and older schema-v2
records may omit `action` and `result`; readers and exports preserve that
absence rather than inventing values. Allowed revision types:
`trial`, `debug`, `fix`, `aggregate`, `publish`, `adopt`. Allowed statuses:
`planned`, `running`, `failed`, `debug`, `accepted`, `superseded`, `abandoned`,
`archived`.

## CLI-generated manifest

Each revision has:

```text
work/<purpose>/<attempt>/<revision>/manifest.json
```

The manifest duplicates selected schema fields for easy review and recovery:

```json
{
  "manifest_schema_version": 1,
  "generated_by": "fileorg",
  "generated_at": "2026-06-30T00:00:00+00:00",
  "entity_id": "001_final_evidence/01_linkage_cst_relax/01_initial_trial",
  "project_root": "/abs/project",
  "purpose": {"id": "001_final_evidence", "title": "Final manuscript evidence", "status": "active"},
  "attempt": {"id": "001_final_evidence/01_linkage_cst_relax", "hypothesis": "...", "status": "active"},
  "revision": {
    "id": "...",
    "type": "trial",
    "status": "planned",
    "reason": "...",
    "action": "Run constrained relaxation",
    "result": null
  },
  "slots": {
    "runs": {"path": "runs/...", "absolute_path": "/abs/project/runs/..."}
  },
  "work_path": "work/...",
  "parents": [],
  "adopted": [],
  "taskmaster": null
}
```

Only the CLI writes this file. Its `slots` object contains only allocated slots.
Regenerate it with:

```bash
python /path/to/fileorg.py --root /project materialize \
  001_final_evidence/01_linkage_cst_relax/01_initial_trial
```

## Taskmaster coupling

Preferred: attach a taskmaster task directory atomically while creating the
revision. The task directory must already exist and contain at least one
recognized truth file:

```bash
python /path/to/fileorg.py --root /project revision create \
  001_final_evidence/01_linkage_cst_relax initial_trial \
  --type trial \
  --reason "Produce evidence tracked by taskmaster" \
  --action "Run and analyze the benchmark" \
  --slot runs --slot analysis --slot logs \
  --task-dir .codex-tasks/20260630-final-evidence --shape single \
  --format json
```

Before any revision schema, slot directory, manifest, or work view is changed,
fileorg mirrors taskmaster's shape detection order: `EPIC.md` selects `epic`;
otherwise a `SPEC.md` `**Shape**` marker selects its decoded value; otherwise
`batch/BATCH.md` selects `batch`; otherwise the shape is `single-full`.
Requested fileorg shape `single` accepts detected `single-full` and legacy
`single`; `batch` and `epic` must match exactly. After the shape matches,
fileorg validates the active truth: `single` and `batch` use `TODO.csv`, while
`epic` uses `SUBTASKS.csv`. The active CSV must be readable with the standard
CSV parser and have unique, non-empty header columns containing `id`, `status`,
and either `task` or `title`. Missing or wrong-shape active truth, empty or
duplicate headers, missing required columns, and read or parse failures abort
visibly. Internal active-truth symlinks are allowed only when
`resolve(strict=True)` keeps their target inside the resolved task directory;
broken or escaping links fail. Standalone attach applies the same validation
to an existing revision:

```bash
python /path/to/fileorg.py --root /project taskmaster attach \
  001_final_evidence/01_linkage_cst_relax/01_initial_trial \
  --task-dir .codex-tasks/20260630-final-evidence --shape single
```

The revision record then includes:

```json
{
  "taskmaster": {
    "task_dir": ".codex-tasks/20260630-final-evidence",
    "shape": "single",
    "truth_files": ["SPEC.md", "TODO.csv", "PROGRESS.md"],
    "attached_at": "2026-06-30T00:00:00+00:00"
  }
}
```

Taskmaster may generate a human-readable `STORY.md` from `SPEC.md`, its truth
CSV, and `PROGRESS.md`. That file is a derived review view, not task truth, so it
is intentionally omitted from `truth_files`. Detailed task execution belongs to
taskmaster; file-organize records every other recognized truth file, the
attachment, and the physical work history.

## Commands

Initialize:

```bash
python /path/to/fileorg.py --root /project init
```

Create purpose and attempt entities, then allocate a complete work revision in
one call:

```bash
purpose=$(python /path/to/fileorg.py --root /project purpose create final_evidence --title "Final evidence")
attempt=$(python /path/to/fileorg.py --root /project attempt create "$purpose" linkage_cst --hypothesis "try constraints")
work_json=$(python /path/to/fileorg.py --root /project revision create \
  "$attempt" initial_trial --type trial \
  --reason "Test the first constrained run" \
  --action "Run constrained relaxation" \
  --slot config --slot runs --slot logs \
  --format json)
```

`--format json` requires an explicit `--action` and at least one `--slot`. It
prints one object containing `revision`, `work_path`, `manifest_path`, and every
selected slot. Work, manifest, and slot entries all use the same shape:

```json
{"relative_path": "runs/...", "absolute_path": "/project/runs/..."}
```

It creates and links only the explicitly selected slots.

For compatibility, the original invocation remains valid. With no `--action`,
`--slot`, or `--format json`, it creates all seven slots, omits unknown
Action/Result fields, and prints only the revision ID:

```bash
revision=$(python /path/to/fileorg.py --root /project revision create \
  "$attempt" initial_trial --type trial --reason "first run")
```

For an existing revision, one `path` call with no `--slot` returns a JSON object
for every registered slot. The work view and each slot include relative and
absolute paths:

```bash
python /path/to/fileorg.py --root /project path REVISION_ID
```

Repeat `--slot` within the same call to return a selected subset:

```bash
python /path/to/fileorg.py --root /project path REVISION_ID \
  --slot runs --slot analysis --slot logs
```

Never loop over slots with separate `path` commands. If any requested slot is
unregistered or its directory is missing, the whole query fails without partial
JSON. An explicit single `path --slot runs` still prints the absolute path for
compatibility only. Path queries do not change taskmaster state.

Adopt a legacy path:

```bash
python /path/to/fileorg.py --root /project adopt data/legacy_result \
  --as REVISION_ID --slot analysis --mode link --name legacy_result \
  --reason "legacy import"
```

Set status:

```bash
python /path/to/fileorg.py --root /project status REVISION_ID \
  --status accepted --reason "validation passed" \
  --result "All linkage geometry checks passed"
```

Export the current schema truth as a stable Markdown story on stdout:

```bash
python /path/to/fileorg.py --root /project export markdown
```

The story starts with a global Timeline ordered by contiguous operation IDs. It
includes semantic creation events, status transitions and their decision
reasons/results, taskmaster attachments, adopted artifacts, and revision-parent
lineage. Technical `init` and `materialize` operations are omitted. The existing
purpose -> attempt -> revision current-state snapshot follows the Timeline and
shows Goal, Hypothesis, Why, Action, latest explicit Result/status, selected
slots, and taskmaster attachment. A missing result remains visibly not recorded;
it is never inferred from status or prose.

Embedded schemas read Timeline events from `organize.schema`; compact schemas
read and validate `organize.operations.jsonl`. Both representations produce the
same Markdown ordering and content without creating a second story truth file.

Export treats schema strings as untrusted presentation data. It normalizes CR/LF
to spaces, escapes Markdown punctuation and raw HTML in prose/headings, and uses
a delimiter long enough to contain backticks safely in inline code spans. Lists
or objects in narrative positions render only an invalid-value marker; their
contents are not stringified. Before rendering, it replaces these credential
forms with the literal `[REDACTED]` marker:

- `Bearer VALUE`;
- `token`, `api_key`/`api-key`, `password`, or `secret` assignments using `:`
  or `=`, including quoted JSON-like keys and values;
- `--token`, `--api-key`/`--api_key`, `--password`, or `--secret` option values.

Redaction is a deterministic export guard, not permission to store credentials
in schema truth.

Validate:

```bash
python /path/to/fileorg.py --root /project check --strict
```

## Strict check

`check --strict` validates registered records and scans the filesystem for:

- missing slot directories;
- missing or non-fileorg manifests;
- manifest content that differs from the complete schema-derived view, ignoring
  only `generated_at`;
- broken `work/` symlinks;
- unmanaged revision directories under managed slot roots;
- forbidden top-level roots such as `outputs/`, `benchmark_outputs/`,
  `clean_results/`, `manifests/`, and `tmp/` unless explicitly listed as legacy;
- root-level scheduler `*.out` files.
