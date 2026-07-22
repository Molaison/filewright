# fileorg schema reference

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

Mutating commands hold an exclusive cross-process lock at `archive/fileorg/.fileorg.lock` from schema read through filesystem materialization and schema commit. Compact commits append and fsync the sidecar before atomically replacing the schema. If schema commit fails, fileorg restores the exact prior schema and sidecar bytes; a rollback failure is reported as an error and requires manual recovery from those files. A failed new revision creation also removes only paths it created, so it does not leave unregistered slot directories or manifests.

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

Invalid taskmaster input aborts before any revision schema, slot directory, or
work view is created. Standalone attach remains available for an existing
revision:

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

The story is grouped by purpose, attempt, and revision creation time and shows
Goal, Hypothesis, Why, Action, explicit Result/status, selected slots, and any
taskmaster attachment. A missing result is shown as not recorded; it is never
inferred from status or prose. Compact schemas validate the JSONL operations
sidecar while keeping `organize.schema` revision records as narrative truth.

Validate:

```bash
python /path/to/fileorg.py --root /project check --strict
```

## Strict check

`check --strict` validates registered records and scans the filesystem for:

- missing slot directories;
- missing or non-fileorg manifests;
- broken `work/` symlinks;
- unmanaged revision directories under managed slot roots;
- forbidden top-level roots such as `outputs/`, `benchmark_outputs/`,
  `clean_results/`, `manifests/`, and `tmp/` unless explicitly listed as legacy;
- root-level scheduler `*.out` files.
