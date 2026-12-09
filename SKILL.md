---
name: file-organize
description: Organize retained experiment artifacts by goal, strategy, revision, and role. Use to allocate artifact slots or find earlier work in a Filewright project.
---

# Filewright

Use `fileorg` for the managed hierarchy **purpose → attempt → revision → slot**:
the goal, strategy, independently reviewable work, and artifact role. Do not
create, rename, or move managed directories by hand or edit their manifests.

1. **Choose the project.** Run from its root or pass `fileorg --root DIR`
   before the command. Use `fileorg init` at the concrete project root before
   the first retained output. It does not migrate existing layouts. Skip
   Filewright for a disposable probe or a routine edit at a known path.
2. **Reuse before allocating.** If the location is unknown, run
   `fileorg query KEYWORD --format json`. Query matches revision records, not
   artifact names or contents. Use an existing purpose for the same goal and
   an existing attempt for the same strategy. If either is genuinely new, use
   `purpose create` or `attempt create` and keep the printed ID.
3. **Allocate only the roles you need.** Run
   `fileorg revision create ATTEMPT_ID SLUG --slot ROLE`, with an unnumbered
   slug. Repeat `--slot` for additional roles. Name the concrete reason and
   action with `--reason` and `--action`. Use `--format json` to get the ID,
   work view, manifest and slot paths in one receipt. If only the artifact
   role is new, use `fileorg revision add-slot REVISION_ID --slot ROLE`.
4. **Keep retries with the original work.** Reuse the revision while
   finishing, repairing, or retrying the same experiment. Read the
   [reuse rules](references/reuse-boundaries.md#production-runs) before
   allocating slots for a production run or changing an existing batch.
5. **Write through the work view.** Put raw outputs in `runs`, derived
   measurements in `analysis`, and diagnostics in `logs`. Run
   `fileorg check --strict` after changing the managed hierarchy. It checks
   paths and manifests, not experiment results.

Use `fileorg --help` to see the commands. If `fileorg` is not on PATH, run
`python3` with the bundled `scripts/fileorg.py` as the entrypoint. See the
[worked example](README.md#quickstart) and [slot guide](references/schema.md).
