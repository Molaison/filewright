# Project layout

`organize.schema` is the project-local JSON index. A purpose records a goal;
its attempts record strategies; their revisions record separately reviewable
work. IDs have the form `001_goal/01_strategy/01_revision`. Use the ID
printed by a create command: numbers are allocated independently under each
parent.

A revision gets `work/<revision-id>/manifest.json` and a relative symlink
for each requested slot. Each link points to `<role>/<revision-id>/`. Write
through either path; they name the same files. Choose a slot by artifact role,
not file extension:

| Slot | Put here |
| --- | --- |
| `inputs` | Input samples or data |
| `config` | Parameters used for this revision |
| `runs` | Retained raw outputs |
| `analysis` | Derived measurements and comparisons |
| `logs` | Execution and diagnostic logs |
| `scratch` | Disposable intermediate files |
| `publish` | Deliverables for readers |

The index uses the `filewright/1` format marker. The index and manifests use
project-relative paths; JSON command receipts also provide absolute paths
for callers. Do not edit generated records. `check` compares registered
directories, manifests and slot links to the index. `check --strict` also
looks for unregistered paths in the managed hierarchy, stopping at the
revision directories without reading artifacts.
