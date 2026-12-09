# Reuse boundaries

The hierarchy records what changed, not when a command ran.

- **Purpose:** reuse while the question or deliverable is the same. A later
  phase of the same work does not need a new purpose.
- **Attempt:** reuse while the hypothesis or strategy is the same. A new
  input set or parameter value tested with the same strategy normally belongs
  in a new revision under that attempt.
- **Revision:** reuse while completing the same work, filling a gap, or
  retrying an interrupted execution. Use `revision add-slot` when the same
  work needs a new artifact role. Allocate a separate revision if changed
  inputs or configuration need an independent comparison.
- **Artifact:** update the canonical file if the audience, source, and purpose
  stay the same. Keep artifacts from different sources separate when readers
  need to inspect them independently.

## Production runs

1. Keep code changes in version control. A validation run that checks the
   code is not a production run. Record the code version and configuration
   used for each retained production execution.
2. Allocate `runs` and `logs` before submitting long-running work. Stages,
   repeats, retries, and extensions of the same experiment reuse these slots.
   Give independently retained repeats distinct IDs inside `runs`.
3. Record expected sample IDs, output paths, and acceptance criteria in the
   run record before execution. That record, not Filewright, owns run
   membership, job handles, and execution status.
4. Fill missing outputs at their original positions. Keep failure evidence
   apart from accepted outputs. Append new positions for an extension; do not
   overwrite valid results or count a retry as another sample.
