#!/usr/bin/env python3
"""Low-freedom project file organization CLI.

The CLI owns project path allocation and manifest generation for the
file-organize skill. Agents should request paths from this CLI instead of
hand-writing managed directory names.
"""

from __future__ import annotations

import argparse
import csv
import fcntl
import html
import json
import os
import re
import shutil
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SCHEMA_NAME = "organize.schema"
OPERATIONS_SIDECAR_NAME = "organize.operations.jsonl"
SCHEMA_VERSION = 2
MANIFEST_VERSION = 1

_PENDING_OPERATIONS_KEY = "_fileorg_pending_operations"

SLOT_DIRS: dict[str, str] = {
    "inputs": "inputs",
    "config": "config",
    "runs": "runs",
    "analysis": "analysis",
    "logs": "logs",
    "scratch": "scratch",
    "publish": "publish",
}
LEGACY_V1_KIND_DIRS: dict[str, str] = {
    "analysis": "analysis",
    "config": "config",
    "input": "inputs",
    "inputs": "inputs",
    "log": "logs",
    "logs": "logs",
    "publish": "publish",
    "run": "runs",
    "runs": "runs",
    "scratch": "scratch",
}

WORK_ROOT = "work"
ARCHIVE_ROOT = "archive/fileorg"
LOCK_NAME = ".fileorg.lock"

BASE_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
PURPOSE_ID_RE = re.compile(r"^\d{3}_[a-z][a-z0-9_-]*$")
ATTEMPT_REVISION_ID_RE = re.compile(r"^\d{2}_[a-z][a-z0-9_-]*$")

REVISION_TYPES = {"trial", "debug", "fix", "aggregate", "publish", "adopt"}
PURPOSE_STATUSES = {"active", "accepted", "abandoned", "published", "archived"}
ATTEMPT_STATUSES = {"active", "accepted", "abandoned", "superseded", "archived"}
REVISION_STATUSES = {
    "planned",
    "running",
    "failed",
    "debug",
    "accepted",
    "superseded",
    "abandoned",
    "archived",
}

SEMANTIC_OPERATION_STRING_FIELDS: dict[str, tuple[str, ...]] = {
    "purpose_create": ("purpose", "title", "description"),
    "attempt_create": ("purpose", "attempt", "hypothesis"),
    "revision_create": ("revision", "type", "reason", "action"),
    "status": ("entity", "status", "reason", "result"),
    "taskmaster_attach": ("revision", "task_dir", "shape"),
    "adopt": (
        "revision",
        "slot",
        "source",
        "path",
        "mode",
        "reason",
        "adopted_at",
    ),
}
SEMANTIC_OPERATION_STRING_LIST_FIELDS: dict[str, tuple[str, ...]] = {
    "revision_create": ("slots", "parents"),
}

AGENTS_START = "<!-- file-organize:start -->"
AGENTS_END = "<!-- file-organize:end -->"
AGENTS_NOTICE = (
    "This project uses the file-organize skill. Do not hand-create managed "
    "paths under inputs/, config/, runs/, analysis/, logs/, scratch/, "
    "publish/, or work/. Use one fileorg `revision create --format json` call "
    "with explicit `--action` and `--slot` values to allocate a work revision "
    "with only its required slots. Its JSON output contains the "
    "work and slot paths. For existing work, one `path` call returns all "
    "allocated slots or all requested `--slot` values; do not query in a loop. "
    "manifest.json files are CLI-generated only. Couple multi-step work to "
    "taskmaster in the same creation call when possible."
)
LEGACY_AGENTS_NOTICE = (
    "This project uses the file-organize skill. Do not hand-create managed "
    "paths under inputs/, config/, runs/, analysis/, logs/, scratch/, "
    "publish/, or work/. Use the bundled fileorg CLI to create purpose -> "
    "attempt -> revision entities and to request slot paths. manifest.json "
    "files are CLI-generated only. Couple multi-step work to taskmaster by "
    "attaching the relevant .codex-tasks directory to the active revision."
)

FORBIDDEN_ROOTS = {
    "benchmark_outputs",
    "outputs",
    "clean_results",
    "manifests",
    "tmp",
}

ALLOWED_UNMANAGED_ROOTS = {
    ".beads",
    ".codex",
    ".codex-tasks",
    ".git",
    ".github",
    ".pytest_cache",
    "AGENTS.md",
    "README.md",
    "archive",
    "data",
    "docs",
    "organize.schema",
    "scripts",
    "tests",
}


class FileorgError(Exception):
    """Visible CLI error."""


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def fail(message: str) -> None:
    raise FileorgError(message)


def resolve_root(root: str) -> Path:
    return Path(root).expanduser().resolve()


def schema_path(root: Path) -> Path:
    return root / SCHEMA_NAME


def validate_base_slug(label: str, value: str) -> None:
    if re.match(r"^\d+[_-]", value):
        fail(
            f"{label} must not include a numeric prefix; got {value!r}. "
            "Let fileorg allocate numbering."
        )
    if not BASE_SLUG_RE.fullmatch(value):
        fail(
            f"{label} must match {BASE_SLUG_RE.pattern}; got {value!r}. "
            "Use lower-case ASCII letters, digits, '_' or '-'."
        )


def validate_narrative_scalar(label: str, value: str | None) -> None:
    if value is not None and ("\r" in value or "\n" in value):
        fail(f"{label} must be one line; CR/LF are not allowed.")


def validate_purpose_id(value: str) -> None:
    if not PURPOSE_ID_RE.fullmatch(value):
        fail(f"purpose id must look like 001_slug; got {value!r}.")


def validate_attempt_or_revision_id(label: str, value: str) -> None:
    if not ATTEMPT_REVISION_ID_RE.fullmatch(value):
        fail(f"{label} id must look like 01_slug; got {value!r}.")


def empty_schema(root: Path) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "project_root": str(root),
        "model": ["purpose", "attempt", "revision", "slot"],
        "slots": SLOT_DIRS,
        "work_root": WORK_ROOT,
        "archive_root": ARCHIVE_ROOT,
        "agents_notice": AGENTS_NOTICE,
        "policies": {
            "path_allocation": "All managed paths are allocated by fileorg CLI.",
            "manifest": "manifest.json files are generated only by fileorg CLI.",
            "numbering": "purpose, attempt, and revision numeric prefixes are assigned by fileorg CLI.",
            "no_fallback": "If no purpose/attempt/revision exists, stop and create one; do not create misc/tmp outputs.",
            "taskmaster": "For multi-step work, attach the .codex-tasks task directory to the active revision.",
        },
        "legacy_roots": {},
        "purposes": {},
        "attempts": {},
        "revisions": {},
        "operations": [],
    }


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    encoded = json.dumps(data, indent=2, sort_keys=True) + "\n"
    atomic_write_bytes(path, encoded.encode("utf-8"))


def fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "wb", dir=str(path.parent), delete=False
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.replace(path)
        fsync_directory(path.parent)
    except Exception as exc:
        try:
            if temp_path is not None and temp_path.exists():
                temp_path.unlink()
        except OSError as cleanup_exc:
            raise OSError(
                f"atomic write failed ({exc}); temporary file cleanup failed: "
                f"{cleanup_exc}"
            ) from exc
        raise


@contextmanager
def fileorg_lock(root: Path, *, exclusive: bool):
    """Hold one project lock for a complete read-only or mutating command."""
    lock_path = root / ARCHIVE_ROOT / LOCK_NAME
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a+", encoding="utf-8")
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(handle.fileno(), mode)
    except OSError as exc:
        fail(f"Cannot acquire fileorg lock {lock_path}: {exc}")
    try:
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()
        except OSError as exc:
            fail(f"Cannot release fileorg lock {lock_path}: {exc}")


def read_raw_json(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except json.JSONDecodeError as exc:
        fail(
            f"{path} is not JSON ({exc}). If this is a legacy text map, run "
            "`fileorg init --replace-legacy-text-schema` after reviewing it."
        )
    if not isinstance(data, dict):
        fail(f"{path} must contain a JSON object.")
    return data


def operations_sidecar_path(root: Path) -> Path:
    return root / OPERATIONS_SIDECAR_NAME


def operation_storage(data: dict[str, Any]) -> str:
    has_embedded = "operations" in data
    has_compact = "operation_count" in data
    if has_embedded == has_compact:
        fail(
            f"{SCHEMA_NAME} must use exactly one operation representation: "
            "operations or operation_count."
        )
    if has_embedded:
        if not isinstance(data["operations"], list):
            fail(f"{SCHEMA_NAME} operations must be an array.")
        return "embedded"
    count = data["operation_count"]
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        fail(f"{SCHEMA_NAME} operation_count must be a non-negative integer.")
    return "compact"


def validate_operation_records(records: list[Any], source: str) -> None:
    for index, record in enumerate(records, start=1):
        if not isinstance(record, dict):
            fail(f"{source}:{index} must contain a JSON object.")
        expected_id = f"op-{index:06d}"
        if record.get("id") != expected_id:
            fail(
                f"{source}:{index} operation id {record.get('id')!r} "
                f"!= expected {expected_id!r}."
            )
        if not isinstance(record.get("timestamp"), str):
            fail(f"{source}:{index} operation timestamp must be a string.")
        operation = record.get("operation")
        if not isinstance(operation, str):
            fail(f"{source}:{index} operation name must be a string.")
        for field in SEMANTIC_OPERATION_STRING_FIELDS.get(operation, ()):
            if field in record and not isinstance(record[field], str):
                fail(
                    f"{source}:{index} {operation}.{field} must be a string."
                )
        for field in SEMANTIC_OPERATION_STRING_LIST_FIELDS.get(operation, ()):
            if field not in record:
                continue
            value = record[field]
            if not isinstance(value, list) or not all(
                isinstance(item, str) for item in value
            ):
                fail(
                    f"{source}:{index} {operation}.{field} must be an array of strings."
                )


def read_compact_operations(root: Path, count: int) -> list[dict[str, Any]]:
    path = operations_sidecar_path(root)
    if not path.is_file():
        fail(f"compact {SCHEMA_NAME} is missing {OPERATIONS_SIDECAR_NAME}.")
    records: list[Any] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    fail(f"{path}:{line_number} is not JSON ({exc}).")
    except OSError as exc:
        fail(f"Cannot read {path}: {exc}")
    validate_operation_records(records, str(path))
    if len(records) != count:
        fail(
            f"{SCHEMA_NAME} operation_count {count} does not match "
            f"{OPERATIONS_SIDECAR_NAME} records {len(records)}."
        )
    return records


def validate_compact_operations(root: Path, count: int) -> None:
    read_compact_operations(root, count)


def read_operation_records(root: Path, data: dict[str, Any]) -> list[dict[str, Any]]:
    if operation_storage(data) == "embedded":
        records = data["operations"]
        validate_operation_records(records, f"{SCHEMA_NAME} operations")
        return records
    return read_compact_operations(root, data["operation_count"])


def read_schema(root: Path) -> dict[str, Any]:
    path = schema_path(root)
    if not path.exists():
        fail(f"{SCHEMA_NAME} is missing. Run `fileorg --root {root} init` first.")
    data = read_raw_json(path)
    version = data.get("schema_version")
    if version != SCHEMA_VERSION:
        fail(
            f"Unsupported schema_version {version!r}; expected {SCHEMA_VERSION}. "
            "Use a migration/adopt workflow instead of editing paths by hand."
        )
    if data.get("slots") != SLOT_DIRS:
        fail("organize.schema slots do not match this fileorg version.")
    if operation_storage(data) == "compact":
        validate_compact_operations(root, data["operation_count"])
    else:
        validate_operation_records(data["operations"], f"{SCHEMA_NAME} operations")
    return data


def read_legacy_v1_schema(root: Path) -> dict[str, Any]:
    path = schema_path(root)
    if not path.exists():
        fail(f"{SCHEMA_NAME} is missing. Run `fileorg --root {root} init` first.")
    data = read_raw_json(path)
    if data.get("schema_version") != 1:
        fail("legacy v1 command can only operate on schema_version 1 projects.")
    if not isinstance(data.get("entities"), dict):
        fail("legacy v1 organize.schema is missing an entities object.")
    if not isinstance(data.get("operations"), list):
        fail("legacy v1 organize.schema is missing an operations list.")
    return data


def legacy_v1_operation_id(data: dict[str, Any]) -> str:
    max_id = 0
    for op in data.get("operations", []):
        value = str(op.get("id", ""))
        match = re.fullmatch(r"op-(\d+)", value)
        if match:
            max_id = max(max_id, int(match.group(1)))
    return f"op-{max_id + 1:06d}"


def legacy_v1_entity_id(kind: str, epic: str, task: str, revision: str) -> str:
    return f"{kind}:{epic}/{task}/{revision}"


def legacy_v1_path(kind: str, epic: str, task: str, revision: str) -> str:
    root_name = LEGACY_V1_KIND_DIRS.get(kind)
    if root_name is None:
        fail(
            f"legacy kind must be one of {', '.join(sorted(LEGACY_V1_KIND_DIRS))}; "
            f"got {kind!r}."
        )
    return str(Path(root_name) / epic / task / revision)


def legacy_v1_validate_token(label: str, value: str) -> None:
    if "/" in value or value in {"", ".", ".."}:
        fail(f"{label} must be a single path token; got {value!r}.")


def append_compact_operations(root: Path, start_count: int, records: list[dict[str, Any]]) -> None:
    if not records:
        return
    path = operations_sidecar_path(root)
    try:
        with path.open("a", encoding="utf-8") as handle:
            for offset, record in enumerate(records, start=1):
                expected_id = f"op-{start_count + offset:06d}"
                if record.get("id") != expected_id:
                    fail(
                        f"pending operation id {record.get('id')!r} != expected "
                        f"{expected_id!r}."
                    )
                handle.write(json.dumps(record, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        fail(f"Cannot append {OPERATIONS_SIDECAR_NAME}: {exc}")


def file_snapshot(path: Path) -> bytes | None:
    try:
        return path.read_bytes() if path.exists() else None
    except OSError as exc:
        fail(f"Cannot snapshot {path}: {exc}")


def restore_file_snapshot(path: Path, snapshot: bytes | None) -> None:
    if snapshot is None:
        if path.exists():
            path.unlink()
    else:
        atomic_write_bytes(path, snapshot)


def write_schema(root: Path, data: dict[str, Any]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    storage = operation_storage(data)
    pending = data.pop(_PENDING_OPERATIONS_KEY, [])
    if not isinstance(pending, list) or not all(isinstance(record, dict) for record in pending):
        fail("internal pending operation records are invalid.")
    schema = schema_path(root)
    sidecar = operations_sidecar_path(root)
    schema_before = file_snapshot(schema)
    sidecar_before = file_snapshot(sidecar) if storage == "compact" else None
    try:
        if storage == "compact":
            count = data["operation_count"]
            validate_compact_operations(root, count)
            append_compact_operations(root, count, pending)
            data["operation_count"] = count + len(pending)
        elif pending:
            fail("embedded operation schema cannot contain pending operation records.")
        data["project_root"] = str(root)
        data["schema_version"] = SCHEMA_VERSION
        data["slots"] = SLOT_DIRS
        data["work_root"] = WORK_ROOT
        data["archive_root"] = ARCHIVE_ROOT
        data["agents_notice"] = AGENTS_NOTICE
        atomic_write_json(schema, data)
    except Exception as exc:
        rollback_errors: list[str] = []
        for path, snapshot in ((schema, schema_before), (sidecar, sidecar_before)):
            if path == sidecar and storage != "compact":
                continue
            try:
                restore_file_snapshot(path, snapshot)
            except OSError as rollback_exc:
                rollback_errors.append(f"{path}: {rollback_exc}")
        if rollback_errors:
            fail(
                f"schema commit failed ({exc}); rollback failed: "
                + "; ".join(rollback_errors)
            )
        if isinstance(exc, FileorgError):
            raise
        fail(f"schema commit failed and prior files were restored: {exc}")


def operation_id(data: dict[str, Any]) -> str:
    storage = operation_storage(data)
    count = len(data["operations"]) if storage == "embedded" else data["operation_count"]
    pending = data.get(_PENDING_OPERATIONS_KEY, [])
    if not isinstance(pending, list):
        fail("internal pending operation records are invalid.")
    return f"op-{count + len(pending) + 1:06d}"


def add_operation(data: dict[str, Any], op: str, **details: Any) -> str:
    op_id = operation_id(data)
    record = {"id": op_id, "timestamp": now(), "operation": op}
    record.update(details)
    if operation_storage(data) == "embedded":
        data["operations"].append(record)
    else:
        data.setdefault(_PENDING_OPERATIONS_KEY, []).append(record)
    return op_id


def write_agents_notice(root: Path) -> None:
    path = root / "AGENTS.md"
    block = f"{AGENTS_START}\n{AGENTS_NOTICE}\n{AGENTS_END}\n"
    if path.exists():
        text = path.read_text(encoding="utf-8")
        pattern = re.compile(
            re.escape(AGENTS_START) + r".*?" + re.escape(AGENTS_END) + r"\n?",
            re.DOTALL,
        )
        if pattern.search(text):
            updated = pattern.sub(block, text)
        else:
            updated = text.rstrip() + "\n\n" + block
    else:
        updated = "# Project Agent Instructions\n\n" + block
    atomic_write_bytes(path, updated.encode("utf-8"))


def ensure_relative_to_root(root: Path, path: Path) -> Path:
    resolved = path.expanduser().resolve()
    try:
        return resolved.relative_to(root)
    except ValueError:
        fail(f"Path {resolved} is outside project root {root}.")


def next_number(existing: list[dict[str, Any]], width: int) -> int:
    used: set[int] = set()
    for record in existing:
        number = record.get("number")
        if isinstance(number, int):
            used.add(number)
    candidate = 1
    while candidate in used:
        candidate += 1
    if candidate >= 10**width:
        fail(f"No {width}-digit identifiers remain.")
    return candidate


def purpose_id(number: int, slug: str) -> str:
    return f"{number:03d}_{slug}"


def attempt_or_revision_id(number: int, slug: str) -> str:
    return f"{number:02d}_{slug}"


def split_attempt_ref(ref: str) -> tuple[str, str]:
    parts = ref.strip("/").split("/")
    if len(parts) != 2:
        fail(f"attempt ref must be <purpose>/<attempt>; got {ref!r}.")
    validate_purpose_id(parts[0])
    validate_attempt_or_revision_id("attempt", parts[1])
    return parts[0], parts[1]


def split_revision_ref(ref: str) -> tuple[str, str, str]:
    parts = ref.strip("/").split("/")
    if len(parts) != 3:
        fail(f"revision ref must be <purpose>/<attempt>/<revision>; got {ref!r}.")
    validate_purpose_id(parts[0])
    validate_attempt_or_revision_id("attempt", parts[1])
    validate_attempt_or_revision_id("revision", parts[2])
    return parts[0], parts[1], parts[2]


def attempt_id(purpose: str, attempt: str) -> str:
    return f"{purpose}/{attempt}"


def revision_id(purpose: str, attempt: str, revision: str) -> str:
    return f"{purpose}/{attempt}/{revision}"


def get_purpose(data: dict[str, Any], purpose: str) -> dict[str, Any]:
    record = data["purposes"].get(purpose)
    if record is None:
        fail(f"Unknown purpose: {purpose}")
    return record


def get_attempt(data: dict[str, Any], purpose: str, attempt: str) -> dict[str, Any]:
    get_purpose(data, purpose)
    aid = attempt_id(purpose, attempt)
    record = data["attempts"].get(aid)
    if record is None:
        fail(f"Unknown attempt: {aid}")
    return record


def get_revision(data: dict[str, Any], purpose: str, attempt: str, revision: str) -> dict[str, Any]:
    get_attempt(data, purpose, attempt)
    rid = revision_id(purpose, attempt, revision)
    record = data["revisions"].get(rid)
    if record is None:
        fail(f"Unknown revision: {rid}")
    return record


def slot_relpath(slot: str, purpose: str, attempt: str, revision: str) -> str:
    return str(Path(SLOT_DIRS[slot]) / purpose / attempt / revision)


def work_relpath(purpose: str, attempt: str, revision: str) -> str:
    return str(Path(WORK_ROOT) / purpose / attempt / revision)


def relative_symlink_target(link_path: Path, target_path: Path) -> str:
    return os.path.relpath(str(target_path), start=str(link_path.parent))


def symlink_points_to(link_path: Path, target_path: Path) -> bool:
    if not link_path.is_symlink():
        return False
    current = os.readlink(link_path)
    current_abs = (link_path.parent / current).resolve()
    return current_abs == target_path.resolve()


def taskmaster_truth_files(root: Path, task_dir_rel: str) -> list[str]:
    task_dir = root / task_dir_rel
    names = [
        "SPEC.md",
        "EPIC.md",
        "TODO.csv",
        "SUBTASKS.csv",
        "PROGRESS.md",
        "batch/BATCH.md",
        "batch/workers-input.csv",
        "batch/workers-output.csv",
    ]
    return [name for name in names if (task_dir / name).is_file()]


def validate_taskmaster_truth_csv(path: Path) -> None:
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            header = next(csv.reader(handle, strict=True), None)
    except (OSError, UnicodeError, csv.Error) as exc:
        fail(f"Cannot read taskmaster truth CSV {path}: {exc}")
    if not header:
        fail(f"Taskmaster truth CSV has no header: {path}")
    if any(not field.strip() for field in header):
        fail(f"Taskmaster truth CSV has an empty header column: {path}")
    duplicates = sorted({field for field in header if header.count(field) > 1})
    if duplicates:
        fail(f"Taskmaster truth CSV has duplicate header columns {duplicates}: {path}")
    missing = sorted({"id", "status"} - set(header))
    if missing:
        fail(f"Taskmaster truth CSV is missing required columns {missing}: {path}")
    if "task" not in header and "title" not in header:
        fail(
            "Taskmaster truth CSV is missing task label column 'task' or "
            f"'title': {path}"
        )


def resolve_taskmaster_active_truth(task_dir: Path, name: str) -> Path:
    candidate = task_dir / name
    try:
        resolved_task_dir = task_dir.resolve(strict=True)
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        fail(f"Cannot resolve taskmaster active truth {candidate}: {exc}")
    try:
        resolved.relative_to(resolved_task_dir)
    except ValueError:
        fail(
            f"Taskmaster active truth {candidate} escapes taskmaster task "
            f"directory {resolved_task_dir}."
        )
    if not resolved.is_file():
        fail(f"Taskmaster active truth is not a file: {candidate}")
    return resolved


def detected_taskmaster_shape(task_dir: Path) -> str:
    if (task_dir / "EPIC.md").is_file():
        return "epic"
    spec = task_dir / "SPEC.md"
    if spec.is_file():
        try:
            spec_text = spec.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            fail(f"Cannot read taskmaster shape from {spec}: {exc}")
        match = re.search(
            r"^- \*\*Shape\*\*: `(?P<shape>[^`]+)`\s*$",
            spec_text,
            re.MULTILINE,
        )
        if match:
            return html.unescape(match.group("shape"))
    if (task_dir / "batch" / "BATCH.md").is_file():
        return "batch"
    return "single-full"


def validate_taskmaster_shape(task_dir: Path, requested_shape: str) -> None:
    accepted = {
        "single": {"single-full", "single"},
        "batch": {"batch"},
        "epic": {"epic"},
    }
    if requested_shape not in accepted:
        fail(f"Unsupported taskmaster shape: {requested_shape!r}")
    detected_shape = detected_taskmaster_shape(task_dir)
    if detected_shape not in accepted[requested_shape]:
        fail(
            f"Requested taskmaster shape {requested_shape!r} does not match "
            f"detected shape {detected_shape!r} in {task_dir}."
        )


def taskmaster_attachment(root: Path, task_dir: str, shape: str) -> dict[str, Any]:
    task_dir_path = root / task_dir if not Path(task_dir).is_absolute() else Path(task_dir)
    task_dir_rel = str(ensure_relative_to_root(root, task_dir_path))
    if not (root / task_dir_rel).is_dir():
        fail(f"taskmaster task directory does not exist: {root / task_dir_rel}")
    validate_taskmaster_shape(root / task_dir_rel, shape)
    truth_files = taskmaster_truth_files(root, task_dir_rel)
    task_dir_path = root / task_dir_rel
    active_truth = "SUBTASKS.csv" if shape == "epic" else "TODO.csv"
    if not truth_files:
        if (task_dir_path / active_truth).is_symlink():
            resolve_taskmaster_active_truth(task_dir_path, active_truth)
        fail(
            f"No taskmaster truth files found under {task_dir_rel}; expected "
            "TODO.csv, SPEC.md, EPIC.md, or SUBTASKS.csv."
        )
    if active_truth not in truth_files:
        if (task_dir_path / active_truth).is_symlink():
            resolve_taskmaster_active_truth(task_dir_path, active_truth)
        detected = ", ".join(truth_files)
        fail(
            f"Taskmaster shape {shape!r} requires active truth {active_truth}; "
            f"detected: {detected}."
        )
    active_truth_path = resolve_taskmaster_active_truth(task_dir_path, active_truth)
    validate_taskmaster_truth_csv(active_truth_path)
    return {
        "task_dir": task_dir_rel,
        "shape": shape,
        "truth_files": truth_files,
        "attached_at": now(),
    }


def build_manifest(root: Path, data: dict[str, Any], revision: dict[str, Any]) -> dict[str, Any]:
    purpose = data["purposes"][revision["purpose"]]
    attempt = data["attempts"][revision["attempt_id"]]
    slots = {
        slot: {
            "path": rel,
            "absolute_path": str(root / rel),
        }
        for slot, rel in revision["slots"].items()
    }
    revision_manifest = {
        "id": revision["id"],
        "type": revision["type"],
        "status": revision["status"],
        "reason": revision["reason"],
    }
    for field in ("action", "result"):
        if field in revision:
            revision_manifest[field] = revision[field]
    return {
        "manifest_schema_version": MANIFEST_VERSION,
        "generated_by": "fileorg",
        "generated_at": now(),
        "project_root": str(root),
        "entity_id": revision["id"],
        "purpose": {
            "id": purpose["id"],
            "title": purpose["title"],
            "status": purpose["status"],
        },
        "attempt": {
            "id": attempt["id"],
            "hypothesis": attempt["hypothesis"],
            "status": attempt["status"],
        },
        "revision": revision_manifest,
        "slots": slots,
        "work_path": revision["work_path"],
        "parents": revision.get("parents", []),
        "adopted": revision.get("adopted", []),
        "taskmaster": revision.get("taskmaster"),
    }


def write_revision_readme(root: Path, revision: dict[str, Any]) -> None:
    path = root / revision["work_path"] / "README.md"
    text = (
        f"# {revision['id']}\n\n"
        "This work view is generated by `fileorg`. Do not hand-edit "
        "`manifest.json`; regenerate it with `fileorg materialize`.\n\n"
        "Slot links:\n"
        + "".join(f"- `{slot}` -> `{rel}`\n" for slot, rel in revision["slots"].items())
    )
    atomic_write_bytes(path, text.encode("utf-8"))


def materialize_revision(root: Path, data: dict[str, Any], revision: dict[str, Any]) -> None:
    work_dir = root / revision["work_path"]
    work_dir.mkdir(parents=True, exist_ok=True)
    for slot, rel in revision["slots"].items():
        target = root / rel
        target.mkdir(parents=True, exist_ok=True)
        link = work_dir / slot
        expected = relative_symlink_target(link, target)
        if link.exists() or link.is_symlink():
            if not symlink_points_to(link, target):
                fail(
                    f"Work view link {link} already exists and does not point to {target}."
                )
            continue
        link.symlink_to(expected)
    manifest = build_manifest(root, data, revision)
    atomic_write_json(work_dir / "manifest.json", manifest)
    write_revision_readme(root, revision)


def path_exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def snapshot_revision_materializations(
    root: Path,
    revisions: list[dict[str, Any]],
) -> tuple[dict[Path, bool], dict[Path, bytes | None]]:
    path_states: dict[Path, bool] = {}
    file_states: dict[Path, bytes | None] = {}
    for revision in revisions:
        work_dir = root / revision["work_path"]
        for path in [
            work_dir,
            *(root / rel for rel in revision["slots"].values()),
            *(work_dir / slot for slot in revision["slots"]),
        ]:
            current = path
            while current != root:
                path_states.setdefault(current, path_exists(current))
                current = current.parent
        for name in ("manifest.json", "README.md"):
            path = work_dir / name
            file_states.setdefault(path, file_snapshot(path))
    return path_states, file_states


def rollback_revision_materializations(
    snapshot: tuple[dict[Path, bool], dict[Path, bytes | None]],
) -> list[str]:
    path_states, file_states = snapshot
    errors: list[str] = []
    for path, state in file_states.items():
        try:
            restore_file_snapshot(path, state)
        except Exception as exc:
            errors.append(f"{path}: {exc}")
    new_paths = [path for path, existed_before in path_states.items() if not existed_before]
    for path in sorted(new_paths, key=lambda item: len(item.parts), reverse=True):
        if not path_exists(path):
            continue
        try:
            if path.is_symlink() or path.is_file():
                path.unlink()
            else:
                path.rmdir()
        except OSError as exc:
            errors.append(f"{path}: {exc}")
    return errors


def raise_transaction_failure(label: str, exc: Exception, rollback_errors: list[str]) -> None:
    if rollback_errors:
        fail(
            f"{label} failed ({exc}); rollback failed: "
            + "; ".join(rollback_errors)
        )
    if isinstance(exc, FileorgError):
        raise exc
    fail(f"{label} failed and prior files were restored: {exc}")


@contextmanager
def revision_materialization_transaction(
    root: Path,
    revisions: list[dict[str, Any]],
    label: str,
):
    snapshot = snapshot_revision_materializations(root, revisions)
    try:
        yield
    except Exception as exc:
        rollback_errors = rollback_revision_materializations(snapshot)
        raise_transaction_failure(label, exc, rollback_errors)


def cmd_init(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    root.mkdir(parents=True, exist_ok=True)
    path = schema_path(root)
    if path.exists():
        try:
            data = read_raw_json(path)
        except FileorgError:
            if not args.replace_legacy_text_schema:
                raise
            archive_dir = root / ARCHIVE_ROOT
            archive_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            archived = archive_dir / f"{stamp}__legacy_text__organize.schema"
            shutil.move(str(path), str(archived))
            data = empty_schema(root)
            add_operation(
                data,
                "init_replace_legacy_text_schema",
                archived_schema=str(archived.relative_to(root)),
            )
        else:
            version = data.get("schema_version")
            if version != SCHEMA_VERSION:
                fail(
                    f"Existing {SCHEMA_NAME} has schema_version {version!r}; "
                    f"expected {SCHEMA_VERSION}. Use a deliberate migration/adopt workflow."
                )
            data["project_root"] = str(root)
            data["agents_notice"] = AGENTS_NOTICE
            add_operation(data, "init", root=str(root))
    else:
        data = empty_schema(root)
        add_operation(data, "init", root=str(root))
    write_schema(root, data)
    write_agents_notice(root)
    print(str(root))
    return 0


def cmd_purpose_create(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    validate_base_slug("purpose slug", args.slug)
    validate_narrative_scalar("purpose title", args.title)
    validate_narrative_scalar("purpose description", args.description)
    data = read_schema(root)
    number = next_number(list(data["purposes"].values()), 3)
    pid = purpose_id(number, args.slug)
    record = {
        "id": pid,
        "number": number,
        "slug": args.slug,
        "title": args.title,
        "description": args.description or "",
        "status": "active",
        "created_at": now(),
        "updated_at": now(),
        "attempt_ids": [],
    }
    data["purposes"][pid] = record
    add_operation(
        data,
        "purpose_create",
        purpose=pid,
        title=record["title"],
        description=record["description"],
    )
    write_schema(root, data)
    print(pid)
    return 0


def cmd_purpose_list(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    data = read_schema(root)
    for pid in sorted(data["purposes"]):
        record = data["purposes"][pid]
        print(f"{pid}\t{record['status']}\t{record['title']}")
    return 0


def cmd_attempt_create(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    validate_base_slug("attempt slug", args.slug)
    validate_narrative_scalar("attempt hypothesis", args.hypothesis)
    data = read_schema(root)
    purpose = get_purpose(data, args.purpose)
    existing = [data["attempts"][aid] for aid in purpose.get("attempt_ids", [])]
    number = next_number(existing, 2)
    attempt = attempt_or_revision_id(number, args.slug)
    aid = attempt_id(args.purpose, attempt)
    record = {
        "id": aid,
        "purpose": args.purpose,
        "number": number,
        "slug": args.slug,
        "hypothesis": args.hypothesis,
        "status": "active",
        "created_at": now(),
        "updated_at": now(),
        "revision_ids": [],
    }
    data["attempts"][aid] = record
    purpose["attempt_ids"].append(aid)
    purpose["updated_at"] = now()
    add_operation(
        data,
        "attempt_create",
        purpose=args.purpose,
        attempt=aid,
        hypothesis=record["hypothesis"],
    )
    write_schema(root, data)
    print(aid)
    return 0


def cmd_attempt_list(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    data = read_schema(root)
    get_purpose(data, args.purpose)
    for aid in sorted(data["attempts"]):
        record = data["attempts"][aid]
        if record["purpose"] == args.purpose:
            print(f"{aid}\t{record['status']}\t{record['hypothesis']}")
    return 0


def path_output(root: Path, relative_path: str) -> dict[str, str]:
    return {
        "relative_path": relative_path,
        "absolute_path": str(root / relative_path),
    }


def revision_paths_output(
    root: Path,
    record: dict[str, Any],
    slots: list[str],
) -> dict[str, Any]:
    return {
        "revision": record["id"],
        "slots": {
            slot: path_output(root, record["slots"][slot])
            for slot in slots
        },
        "work_path": path_output(root, record["work_path"]),
    }


def revision_creation_output(root: Path, record: dict[str, Any]) -> dict[str, Any]:
    output = revision_paths_output(root, record, list(record["slots"]))
    manifest_relpath = str(Path(record["work_path"]) / "manifest.json")
    output["manifest_path"] = path_output(root, manifest_relpath)
    return output


def cmd_revision_create(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    validate_base_slug("revision slug", args.slug)
    validate_narrative_scalar("revision reason", args.reason)
    validate_narrative_scalar("revision action", args.action)
    if args.format == "json" and (args.action is None or args.slot is None):
        fail("--format json requires --action and at least one --slot.")
    if args.action is not None and not args.action.strip():
        fail("revision action must not be empty.")
    if args.type not in REVISION_TYPES:
        fail(f"revision type must be one of {', '.join(sorted(REVISION_TYPES))}.")
    if args.slot is not None and len(set(args.slot)) != len(args.slot):
        fail("each revision slot may be declared only once.")
    if (args.task_dir is None) != (args.shape is None):
        fail("--task-dir and --shape must be provided together.")
    purpose, attempt = split_attempt_ref(args.attempt_ref)
    data = read_schema(root)
    attempt_record = get_attempt(data, purpose, attempt)
    taskmaster = (
        taskmaster_attachment(root, args.task_dir, args.shape)
        if args.task_dir is not None
        else None
    )
    existing = [data["revisions"][rid] for rid in attempt_record.get("revision_ids", [])]
    number = next_number(existing, 2)
    revision = attempt_or_revision_id(number, args.slug)
    rid = revision_id(purpose, attempt, revision)
    parents = args.parent or []
    for parent in parents:
        split_revision_ref(parent)
        if parent not in data["revisions"]:
            fail(f"Unknown parent revision: {parent}")
    selected_slots = set(args.slot or SLOT_DIRS)
    slots = {
        slot: slot_relpath(slot, purpose, attempt, revision)
        for slot in SLOT_DIRS
        if slot in selected_slots
    }
    record = {
        "id": rid,
        "purpose": purpose,
        "attempt": attempt,
        "attempt_id": attempt_id(purpose, attempt),
        "number": number,
        "slug": args.slug,
        "type": args.type,
        "status": "planned",
        "reason": args.reason,
        "created_at": now(),
        "updated_at": now(),
        "slots": slots,
        "work_path": work_relpath(purpose, attempt, revision),
        "parents": parents,
        "adopted": [],
        "taskmaster": taskmaster,
    }
    if args.action is not None:
        record["action"] = args.action
        record["result"] = None
    data["revisions"][rid] = record
    attempt_record["revision_ids"].append(rid)
    attempt_record["updated_at"] = now()
    operation_details = {
        "revision": rid,
        "type": args.type,
        "reason": args.reason,
        "slots": list(slots),
        "parents": parents,
    }
    if args.action is not None:
        operation_details["action"] = args.action
    add_operation(data, "revision_create", **operation_details)
    if taskmaster is not None:
        add_operation(
            data,
            "taskmaster_attach",
            revision=rid,
            task_dir=taskmaster["task_dir"],
            shape=taskmaster["shape"],
        )
    with revision_materialization_transaction(root, [record], "revision creation"):
        materialize_revision(root, data, record)
        write_schema(root, data)
    if args.format == "json":
        print(json.dumps(revision_creation_output(root, record), sort_keys=True))
    else:
        print(rid)
    return 0


def cmd_revision_list(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    purpose, attempt = split_attempt_ref(args.attempt_ref)
    data = read_schema(root)
    get_attempt(data, purpose, attempt)
    prefix = f"{purpose}/{attempt}/"
    for rid in sorted(data["revisions"]):
        if rid.startswith(prefix):
            record = data["revisions"][rid]
            print(f"{rid}\t{record['status']}\t{record['type']}\t{record['reason']}")
    return 0


def cmd_path(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    purpose, attempt, revision = split_revision_ref(args.revision_ref)
    data = read_schema(root)
    record = get_revision(data, purpose, attempt, revision)
    registered = record.get("slots", {})
    requested = args.slot or [slot for slot in SLOT_DIRS if slot in registered]
    if not requested:
        fail(f"Revision {record['id']} has no allocated slots.")
    if len(set(requested)) != len(requested):
        fail("each queried slot may be declared only once.")
    unregistered = [slot for slot in requested if slot not in registered]
    if unregistered:
        if len(unregistered) == 1:
            fail(
                f"Slot {unregistered[0]!r} was not allocated for revision "
                f"{record['id']}."
            )
        fail(
            f"Slots {', '.join(repr(slot) for slot in unregistered)} were not "
            f"allocated for revision {record['id']}."
        )
    missing = [
        str(root / registered[slot])
        for slot in requested
        if not (root / registered[slot]).is_dir()
    ]
    if missing:
        fail(
            "Slot paths are missing: "
            + ", ".join(missing)
            + f". Run `fileorg materialize {record['id']}`."
        )
    if args.slot is not None and len(requested) == 1:
        print(str(root / registered[requested[0]]))
        return 0
    work_path = root / record["work_path"]
    if not work_path.is_dir():
        fail(f"Work path is missing: {work_path}. Run `fileorg materialize {record['id']}`.")
    output = revision_paths_output(root, record, requested)
    print(json.dumps(output, sort_keys=True))
    return 0


def cmd_materialize(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    purpose, attempt, revision = split_revision_ref(args.revision_ref)
    data = read_schema(root)
    record = get_revision(data, purpose, attempt, revision)
    with revision_materialization_transaction(root, [record], "materialize"):
        materialize_revision(root, data, record)
        add_operation(data, "materialize", revision=record["id"])
        write_schema(root, data)
    print(str(root / record["work_path"]))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    validate_narrative_scalar("status reason", args.reason)
    validate_narrative_scalar("status result", args.result)
    data = read_schema(root)
    parts = args.ref.strip("/").split("/")
    if len(parts) == 1:
        validate_purpose_id(parts[0])
        record = get_purpose(data, parts[0])
        allowed = PURPOSE_STATUSES
        entity_type = "purpose"
    elif len(parts) == 2:
        purpose, attempt = split_attempt_ref(args.ref)
        record = get_attempt(data, purpose, attempt)
        allowed = ATTEMPT_STATUSES
        entity_type = "attempt"
    elif len(parts) == 3:
        purpose, attempt, revision = split_revision_ref(args.ref)
        record = get_revision(data, purpose, attempt, revision)
        allowed = REVISION_STATUSES
        entity_type = "revision"
    else:
        fail(f"status ref must be purpose, attempt, or revision id; got {args.ref!r}.")
    if args.result is not None and entity_type != "revision":
        fail("--result can only be recorded for a revision.")
    if args.status not in allowed:
        fail(f"Invalid {entity_type} status {args.status!r}; choose from {sorted(allowed)}.")
    record["status"] = args.status
    record["updated_at"] = now()
    status_event = {"timestamp": now(), "status": args.status, "reason": args.reason}
    operation_details = {"entity": args.ref, "status": args.status, "reason": args.reason}
    if args.result is not None:
        if not args.result.strip():
            fail("revision result must not be empty.")
        record["result"] = args.result
        status_event["result"] = args.result
        operation_details["result"] = args.result
    record.setdefault("status_history", []).append(status_event)
    add_operation(data, "status", **operation_details)
    if entity_type == "purpose":
        affected_revisions = [
            revision
            for revision in data["revisions"].values()
            if revision["purpose"] == record["id"]
        ]
    elif entity_type == "attempt":
        affected_revisions = [
            revision
            for revision in data["revisions"].values()
            if revision["attempt_id"] == record["id"]
        ]
    else:
        affected_revisions = [record]
    with revision_materialization_transaction(root, affected_revisions, "status update"):
        for affected_revision in affected_revisions:
            materialize_revision(root, data, affected_revision)
        write_schema(root, data)
    print(args.ref)
    return 0


def cmd_taskmaster_attach(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    purpose, attempt, revision = split_revision_ref(args.revision_ref)
    data = read_schema(root)
    record = get_revision(data, purpose, attempt, revision)
    attachment = taskmaster_attachment(root, args.task_dir, args.shape)
    record["taskmaster"] = attachment
    record["updated_at"] = now()
    add_operation(
        data,
        "taskmaster_attach",
        revision=record["id"],
        task_dir=attachment["task_dir"],
        shape=args.shape,
    )
    with revision_materialization_transaction(root, [record], "taskmaster attach"):
        materialize_revision(root, data, record)
        write_schema(root, data)
    print(str(root / record["work_path"] / "manifest.json"))
    return 0


def copy_tree_or_file(source: Path, dest: Path) -> None:
    if source.is_dir():
        shutil.copytree(source, dest)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)


def remove_created_path(path: Path) -> None:
    if not path_exists(path):
        return
    if path.is_symlink() or path.is_file():
        path.unlink()
    else:
        shutil.rmtree(path)


def rollback_adopt_transfer(mode: str, source: Path, dest: Path) -> list[str]:
    errors: list[str] = []
    try:
        if mode in {"link", "copy"}:
            remove_created_path(dest)
        elif mode == "move":
            source_exists = path_exists(source)
            dest_exists = path_exists(dest)
            if source_exists and dest_exists:
                remove_created_path(dest)
            elif dest_exists:
                source.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(dest), str(source))
            elif not source_exists:
                fail(f"both adopt source and destination are missing: {source}, {dest}")
    except Exception as exc:
        errors.append(f"adopt transfer {dest} -> {source}: {exc}")
    return errors


def cmd_adopt(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    validate_narrative_scalar("adoption reason", args.reason)
    if args.slot not in SLOT_DIRS:
        fail(f"slot must be one of {', '.join(SLOT_DIRS)}; got {args.slot!r}.")
    purpose, attempt, revision = split_revision_ref(args.revision_ref)
    data = read_schema(root)
    record = get_revision(data, purpose, attempt, revision)
    if args.slot not in record.get("slots", {}):
        fail(f"Slot {args.slot!r} was not allocated for revision {record['id']}.")
    source = Path(args.existing_path)
    if not source.is_absolute():
        source = root / source
    source = source.expanduser().resolve()
    if not source.exists():
        fail(f"adopt source does not exist: {source}")
    source_rel = str(ensure_relative_to_root(root, source))
    name = args.name or source.name
    validate_base_slug("adopted name", name)
    dest = root / record["slots"][args.slot] / name
    if dest.exists() or dest.is_symlink():
        fail(f"adopt destination already exists: {dest}")
    snapshot = snapshot_revision_materializations(root, [record])
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if args.mode == "link":
            dest.symlink_to(relative_symlink_target(dest, source))
        elif args.mode == "copy":
            copy_tree_or_file(source, dest)
        elif args.mode == "move":
            shutil.move(str(source), str(dest))
        else:
            fail(f"adopt mode must be link, copy, or move; got {args.mode!r}.")
        dest_rel = str(dest.relative_to(root))
        adopted = {
            "slot": args.slot,
            "source": source_rel,
            "path": dest_rel,
            "mode": args.mode,
            "reason": args.reason,
            "adopted_at": now(),
        }
        record.setdefault("adopted", []).append(adopted)
        record["updated_at"] = now()
        add_operation(data, "adopt", revision=record["id"], **adopted)
        materialize_revision(root, data, record)
        write_schema(root, data)
    except Exception as exc:
        rollback_errors = rollback_adopt_transfer(args.mode, source, dest)
        rollback_errors.extend(rollback_revision_materializations(snapshot))
        raise_transaction_failure("adopt", exc, rollback_errors)
    print(str(dest))
    return 0


BEARER_SECRET_RE = re.compile(
    r"(?i)(\bBearer\s+)(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;]+)"
)
ASSIGNED_SECRET_RE = re.compile(
    r"(?i)([\"']?(?:token|api[_-]?key|password|secret)[\"']?\s*[:=]\s*)"
    r"(?:\[REDACTED\]|\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;&}\]\r\n]+)"
)
FLAG_SECRET_RE = re.compile(
    r"(?i)(--(?:token|api[-_]?key|password|secret)(?:\s*=\s*|\s+))"
    r"(?:\[REDACTED\]|\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;]+)"
)


def redact_secrets(value: str) -> str:
    value = BEARER_SECRET_RE.sub(lambda match: match.group(1) + "[REDACTED]", value)
    value = FLAG_SECRET_RE.sub(lambda match: match.group(1) + "[REDACTED]", value)
    return ASSIGNED_SECRET_RE.sub(
        lambda match: match.group(1) + "[REDACTED]",
        value,
    )


def story_scalar_text(value: Any) -> str:
    if value is None:
        return "not recorded"
    if not isinstance(value, (str, int, float, bool)):
        return "invalid non-scalar value"
    return redact_secrets(re.sub(r"[\r\n]+", " ", str(value)))


def markdown_text(value: Any) -> str:
    escaped = html.escape(story_scalar_text(value), quote=False)
    escaped = re.sub(r"([\\`*_\[\]|])", r"\\\1", escaped)
    return escaped.replace(r"\[REDACTED\]", "[REDACTED]")


def markdown_code(value: Any) -> str:
    text = html.escape(story_scalar_text(value), quote=False)
    runs = [len(run) for run in re.findall(r"`+", text)]
    fence = "`" * (max(runs, default=0) + 1)
    padding = " " if runs or text.startswith(" ") or text.endswith(" ") else ""
    return f"{fence}{padding}{text}{padding}{fence}"


def story_field(record: dict[str, Any], field: str) -> str:
    if field not in record:
        return "_Not recorded (legacy schema v2 record)._"
    value = record[field]
    if value is None or (isinstance(value, str) and not value.strip()):
        return "_Not recorded yet._"
    if not isinstance(value, (str, int, float, bool)):
        return "_Invalid non-scalar value._"
    return markdown_text(value)


def record_sort_key(record: dict[str, Any]) -> tuple[str, int, str]:
    number = record.get("number")
    return (
        str(record.get("created_at", "")),
        number if isinstance(number, int) else 0,
        str(record.get("id", "")),
    )


def operation_story_field(
    operation: dict[str, Any],
    entity: dict[str, Any],
    field: str,
) -> str:
    if field in operation:
        return story_field(operation, field)
    return story_field(entity, field)


def entity_story_label(ref: str) -> str:
    depth = len(ref.strip("/").split("/"))
    return {1: "Goal", 2: "Attempt", 3: "Work"}.get(depth, "Entity")


def story_event_header(operation: dict[str, Any], text: str) -> str:
    timestamp = operation.get("timestamp", "not recorded")
    operation_id = operation.get("id", "operation id not recorded")
    return f"- {markdown_code(timestamp)} ({markdown_code(operation_id)}) {text}"


def render_story_operation(
    data: dict[str, Any],
    operation: dict[str, Any],
) -> list[str]:
    kind = operation.get("operation")
    if kind == "purpose_create":
        purpose_id_value = str(operation.get("purpose", "unknown purpose"))
        purpose_value = data["purposes"].get(purpose_id_value, {})
        purpose = purpose_value if isinstance(purpose_value, dict) else {}
        title = operation.get("title", purpose.get("title", purpose_id_value))
        lines = [
            story_event_header(
                operation,
                f"Goal created: **{markdown_text(title)}** "
                f"({markdown_code(purpose_id_value)})",
            )
        ]
        description = operation.get("description", purpose.get("description"))
        if description:
            lines.append(f"  - Description: {markdown_text(description)}")
        return lines
    if kind == "attempt_create":
        attempt_id_value = str(operation.get("attempt", "unknown attempt"))
        attempt_value = data["attempts"].get(attempt_id_value, {})
        attempt = attempt_value if isinstance(attempt_value, dict) else {}
        return [
            story_event_header(
                operation,
                f"Attempt created: {markdown_code(attempt_id_value)}",
            ),
            f"  - Hypothesis: {operation_story_field(operation, attempt, 'hypothesis')}",
        ]
    if kind == "revision_create":
        revision_id_value = str(operation.get("revision", "unknown revision"))
        revision_value = data["revisions"].get(revision_id_value, {})
        revision = revision_value if isinstance(revision_value, dict) else {}
        lines = [
            story_event_header(
                operation,
                f"Work created: {markdown_code(revision_id_value)}",
            ),
            f"  - Why: {operation_story_field(operation, revision, 'reason')}",
            f"  - Action: {operation_story_field(operation, revision, 'action')}",
        ]
        parents = operation.get("parents", revision.get("parents", []))
        if parents:
            lines.append(
                "  - Parents: " + ", ".join(markdown_code(parent) for parent in parents)
            )
        slots = operation.get("slots", list(revision.get("slots", {})))
        if slots:
            lines.append(
                "  - Slots: " + ", ".join(markdown_code(slot) for slot in slots)
            )
        return lines
    if kind == "status":
        entity_ref = str(operation.get("entity", "unknown entity"))
        status = operation.get("status", "unknown")
        lines = [
            story_event_header(
                operation,
                f"{entity_story_label(entity_ref)} status: "
                f"{markdown_code(entity_ref)} -> {markdown_code(status)}",
            ),
            f"  - Reason: {story_field(operation, 'reason')}",
        ]
        if "result" in operation:
            lines.append(f"  - Result: {story_field(operation, 'result')}")
        return lines
    if kind == "taskmaster_attach":
        revision_id_value = str(operation.get("revision", "unknown revision"))
        return [
            story_event_header(
                operation,
                f"Taskmaster attached to Work {markdown_code(revision_id_value)}",
            ),
            f"  - Task: {markdown_code(operation.get('task_dir', 'not recorded'))}",
            f"  - Shape: {markdown_code(operation.get('shape', 'not recorded'))}",
        ]
    if kind == "adopt":
        revision_id_value = str(operation.get("revision", "unknown revision"))
        lines = [
            story_event_header(
                operation,
                f"Artifact adopted into Work {markdown_code(revision_id_value)}",
            ),
            f"  - Slot: {markdown_code(operation.get('slot', 'not recorded'))}",
            f"  - Path: {markdown_code(operation.get('path', 'not recorded'))}",
            f"  - Mode: {markdown_code(operation.get('mode', 'not recorded'))}",
            f"  - Why: {story_field(operation, 'reason')}",
        ]
        if operation.get("source"):
            lines.append(f"  - Source: {markdown_code(operation['source'])}")
        return lines
    return []


def render_markdown_story(
    data: dict[str, Any],
    operations: list[dict[str, Any]],
) -> str:
    lines = ["# File-organize Work Story", "", "## Timeline", ""]
    rendered_events = 0
    for operation in operations:
        event_lines = render_story_operation(data, operation)
        if not event_lines:
            continue
        lines.extend(event_lines)
        rendered_events += 1
    if rendered_events == 0:
        lines.append("_No semantic work events recorded._")
    lines.extend(["", "---", ""])
    purposes = sorted(data["purposes"].values(), key=record_sort_key)
    if not purposes:
        lines.append("_No purposes recorded._")
        return "\n".join(lines).rstrip() + "\n"
    for purpose in purposes:
        lines.extend(
            [
                f"## Goal: {markdown_text(purpose.get('title', 'not recorded'))} "
                f"({markdown_code(purpose.get('id', 'not recorded'))})",
                "",
                f"- Status: {markdown_code(purpose.get('status', 'not recorded'))}",
            ]
        )
        if purpose.get("description"):
            lines.append(f"- Description: {markdown_text(purpose['description'])}")
        lines.append("")
        attempts = sorted(
            (
                attempt
                for attempt in data["attempts"].values()
                if attempt.get("purpose") == purpose["id"]
            ),
            key=record_sort_key,
        )
        if not attempts:
            lines.extend(["_No attempts recorded._", ""])
            continue
        for attempt in attempts:
            lines.extend(
                [
                    f"### Attempt: {markdown_code(attempt.get('id', 'not recorded'))}",
                    "",
                    f"- Hypothesis: {story_field(attempt, 'hypothesis')}",
                    f"- Status: {markdown_code(attempt.get('status', 'not recorded'))}",
                    "",
                ]
            )
            revisions = sorted(
                (
                    revision
                    for revision in data["revisions"].values()
                    if revision.get("attempt_id") == attempt["id"]
                ),
                key=record_sort_key,
            )
            if not revisions:
                lines.extend(["_No work revisions recorded._", ""])
                continue
            for revision in revisions:
                lines.extend(
                    [
                        f"#### Work: {markdown_code(revision.get('id', 'not recorded'))}",
                        "",
                        f"- Created: {markdown_code(revision.get('created_at', 'not recorded'))}",
                        f"- Type: {markdown_code(revision.get('type', 'not recorded'))}",
                        f"- Status: {markdown_code(revision.get('status', 'not recorded'))}",
                        f"- Why: {story_field(revision, 'reason')}",
                        f"- Action: {story_field(revision, 'action')}",
                        f"- Result: {story_field(revision, 'result')}",
                    ]
                )
                slots = revision.get("slots", {})
                if isinstance(slots, dict) and slots:
                    lines.append("- Slots:")
                    for slot in SLOT_DIRS:
                        if slot in slots:
                            lines.append(
                                f"  - {markdown_code(slot)}: {markdown_code(slots[slot])}"
                            )
                elif slots:
                    lines.append("- Slots: _Invalid non-object value._")
                else:
                    lines.append("- Slots: _None registered._")
                taskmaster = revision.get("taskmaster")
                if isinstance(taskmaster, dict) and taskmaster:
                    truth_files = taskmaster.get("truth_files", [])
                    if isinstance(truth_files, list):
                        truth = ", ".join(markdown_code(name) for name in truth_files)
                    else:
                        truth = "_Invalid non-array value._"
                    lines.append(
                        f"- Taskmaster: "
                        f"{markdown_code(taskmaster.get('task_dir', 'not recorded'))} "
                        f"(shape: {markdown_code(taskmaster.get('shape', 'not recorded'))}; "
                        f"truth: {truth})"
                    )
                elif taskmaster:
                    lines.append("- Taskmaster: _Invalid non-object value._")
                else:
                    lines.append("- Taskmaster: _Not attached._")
                lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def cmd_export_markdown(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    data = read_schema(root)
    operations = read_operation_records(root, data)
    sys.stdout.write(render_markdown_story(data, operations))
    return 0


def check_agents_notice(root: Path, errors: list[str]) -> None:
    agents = root / "AGENTS.md"
    if not agents.exists():
        errors.append("AGENTS.md is missing")
        return
    text = agents.read_text(encoding="utf-8")
    if AGENTS_NOTICE not in text and LEGACY_AGENTS_NOTICE not in text:
        errors.append("AGENTS.md is missing the current file-organize notice")


def expected_revision_slot_dirs(data: dict[str, Any], slot: str) -> set[str]:
    return {
        record["slots"][slot]
        for record in data["revisions"].values()
        if slot in record.get("slots", {})
    }


def check_registered_records(root: Path, data: dict[str, Any], errors: list[str]) -> None:
    for pid, purpose in data["purposes"].items():
        if purpose.get("id") != pid:
            errors.append(f"purpose key/id mismatch: {pid}")
        if not PURPOSE_ID_RE.fullmatch(pid):
            errors.append(f"invalid purpose id: {pid}")
        if purpose.get("status") not in PURPOSE_STATUSES:
            errors.append(f"invalid purpose status for {pid}: {purpose.get('status')!r}")
    for aid, attempt in data["attempts"].items():
        parts = aid.split("/")
        if len(parts) != 2 or attempt.get("id") != aid:
            errors.append(f"attempt key/id mismatch: {aid}")
            continue
        if parts[0] not in data["purposes"]:
            errors.append(f"attempt {aid} references missing purpose {parts[0]}")
        if attempt.get("status") not in ATTEMPT_STATUSES:
            errors.append(f"invalid attempt status for {aid}: {attempt.get('status')!r}")
    for rid, revision in data["revisions"].items():
        parts = rid.split("/")
        if len(parts) != 3 or revision.get("id") != rid:
            errors.append(f"revision key/id mismatch: {rid}")
            continue
        if revision.get("attempt_id") not in data["attempts"]:
            errors.append(f"revision {rid} references missing attempt {revision.get('attempt_id')}")
        if revision.get("type") not in REVISION_TYPES:
            errors.append(f"invalid revision type for {rid}: {revision.get('type')!r}")
        if revision.get("status") not in REVISION_STATUSES:
            errors.append(f"invalid revision status for {rid}: {revision.get('status')!r}")
        for slot, rel in revision.get("slots", {}).items():
            if slot not in SLOT_DIRS:
                errors.append(f"revision {rid} has unknown slot {slot!r}")
                continue
            expected = slot_relpath(slot, parts[0], parts[1], parts[2])
            if rel != expected:
                errors.append(f"revision {rid} slot {slot} path {rel!r} != expected {expected!r}")
            if not (root / rel).is_dir():
                errors.append(f"revision {rid} slot {slot} path is missing: {rel}")
        work = root / revision.get("work_path", "")
        if not work.is_dir():
            errors.append(f"revision {rid} work path is missing: {revision.get('work_path')}")
            continue
        manifest = work / "manifest.json"
        if not manifest.is_file():
            errors.append(f"revision {rid} manifest is missing: {manifest.relative_to(root)}")
        else:
            try:
                manifest_data = read_raw_json(manifest)
            except FileorgError as exc:
                errors.append(str(exc))
            else:
                if manifest_data.get("generated_by") != "fileorg":
                    errors.append(f"revision {rid} manifest is not marked generated_by=fileorg")
                if manifest_data.get("entity_id") != rid:
                    errors.append(f"revision {rid} manifest entity_id mismatch")
                expected_manifest = build_manifest(root, data, revision)
                manifest_content = dict(manifest_data)
                expected_content = dict(expected_manifest)
                manifest_content.pop("generated_at", None)
                expected_content.pop("generated_at", None)
                if manifest_content != expected_content:
                    errors.append(
                        f"revision {rid} manifest content does not match organize.schema"
                    )
        for slot, rel in revision.get("slots", {}).items():
            link = work / slot
            target = root / rel
            if not symlink_points_to(link, target):
                errors.append(f"revision {rid} work link {slot} is missing or incorrect")


def strict_check_tree(root: Path, data: dict[str, Any], errors: list[str]) -> None:
    legacy_roots = data.get("legacy_roots", {})
    allowed_top = set(ALLOWED_UNMANAGED_ROOTS) | set(SLOT_DIRS.values()) | {WORK_ROOT}
    for child in root.iterdir():
        name = child.name
        if name.startswith(".") and name not in allowed_top:
            continue
        if child.is_file() and name.endswith(".out"):
            errors.append(f"root scheduler log is forbidden; move under logs/: {name}")
        if name in FORBIDDEN_ROOTS and name not in legacy_roots:
            errors.append(
                f"forbidden top-level root {name}/ exists without legacy_roots entry"
            )
        if name not in allowed_top and name not in legacy_roots and name in FORBIDDEN_ROOTS:
            continue
    for slot, root_name in SLOT_DIRS.items():
        slot_root = root / root_name
        if not slot_root.exists():
            continue
        expected = expected_revision_slot_dirs(data, slot)
        for path in slot_root.rglob("*"):
            if not path.is_dir() or path.is_symlink():
                continue
            rel = str(path.relative_to(root))
            depth = len(Path(rel).parts)
            if depth == 4 and rel not in expected:
                errors.append(f"unmanaged {slot} revision directory: {rel}")
            elif depth < 4:
                parts = Path(rel).parts
                if depth == 2 and parts[1] not in data["purposes"]:
                    errors.append(f"unmanaged {slot} purpose directory: {rel}")
                if depth == 3 and f"{parts[1]}/{parts[2]}" not in data["attempts"]:
                    errors.append(f"unmanaged {slot} attempt directory: {rel}")
        for direct_file in slot_root.iterdir():
            if direct_file.is_file() and direct_file.name != ".gitkeep":
                errors.append(f"file directly under managed slot root is forbidden: {direct_file.relative_to(root)}")


def cmd_check(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    raw_data = read_raw_json(schema_path(root))
    if raw_data.get("schema_version") == 1:
        return cmd_legacy_v1_check(args)
    data = read_schema(root)
    errors: list[str] = []
    if data.get("model") != ["purpose", "attempt", "revision", "slot"]:
        errors.append("model must be ['purpose', 'attempt', 'revision', 'slot']")
    if data.get("slots") != SLOT_DIRS:
        errors.append("slots mismatch")
    check_agents_notice(root, errors)
    check_registered_records(root, data, errors)
    if args.strict:
        strict_check_tree(root, data, errors)
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print("OK")
    return 0


def cmd_deprecated_create(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    raw_data = read_raw_json(schema_path(root))
    if raw_data.get("schema_version") == 1:
        return cmd_legacy_v1_create(args)
    fail(
        "The old `create <kind> <epic> <task> <revision>` command is retired. "
        "Use `purpose create`, `attempt create`, then one `revision create` "
        "call with `--action`, every required `--slot`, and `--format json`."
    )


def cmd_legacy_v1_create(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    validate_narrative_scalar("legacy description", args.description)
    for label, value in (
        ("kind", args.kind),
        ("epic", args.epic),
        ("task", args.task),
        ("revision", args.revision),
    ):
        if value is None:
            fail("legacy create usage: create <kind> <epic> <task> <revision> [--description TEXT]")
        legacy_v1_validate_token(label, value)

    data = read_legacy_v1_schema(root)
    kind = args.kind
    entity_id = legacy_v1_entity_id(kind, args.epic, args.task, args.revision)
    rel_path = legacy_v1_path(kind, args.epic, args.task, args.revision)
    entity_path = root / rel_path
    if entity_id in data["entities"]:
        existing = data["entities"][entity_id]
        if existing.get("path") != rel_path:
            fail(f"legacy entity {entity_id} already exists with different path {existing.get('path')!r}.")
        entity_path.mkdir(parents=True, exist_ok=True)
        print(str(entity_path))
        return 0
    if entity_path.exists():
        fail(f"legacy path already exists but is unmanaged: {rel_path}")

    entity_path.mkdir(parents=True, exist_ok=True)
    op_id = legacy_v1_operation_id(data)
    timestamp = now()
    record = {
        "id": entity_id,
        "kind": kind,
        "epic": args.epic,
        "task": args.task,
        "revision": args.revision,
        "path": rel_path,
        "description": args.description or "",
        "status": "active",
        "created_at": timestamp,
        "updated_at": timestamp,
        "operation_ids": [op_id],
    }
    data["entities"][entity_id] = record
    data["operations"].append(
        {
            "id": op_id,
            "timestamp": timestamp,
            "operation": "create",
            "entity_id": entity_id,
            "path": rel_path,
        }
    )
    atomic_write_json(schema_path(root), data)
    print(str(entity_path))
    return 0


def cmd_legacy_v1_check(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    data = read_legacy_v1_schema(root)
    errors: list[str] = []
    if data.get("project_root") != str(root):
        errors.append(f"project_root mismatch: {data.get('project_root')!r} != {str(root)!r}")
    for entity_id, entity in sorted(data["entities"].items()):
        required = {"id", "kind", "epic", "task", "revision", "path", "status"}
        missing = sorted(required - set(entity))
        if missing:
            errors.append(f"{entity_id} missing fields: {','.join(missing)}")
            continue
        expected_id = legacy_v1_entity_id(entity["kind"], entity["epic"], entity["task"], entity["revision"])
        if entity_id != expected_id or entity["id"] != entity_id:
            errors.append(f"entity id mismatch: {entity_id}")
        expected_path = legacy_v1_path(entity["kind"], entity["epic"], entity["task"], entity["revision"])
        if entity["path"] != expected_path:
            errors.append(f"{entity_id} path {entity['path']!r} != expected {expected_path!r}")
        if not (root / entity["path"]).is_dir():
            archive_path = entity.get("archive_path")
            if entity.get("status") == "archived" and archive_path and (root / archive_path).exists():
                continue
            errors.append(f"{entity_id} path is missing: {entity['path']}")
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print("OK")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fileorg",
        description="Low-freedom file organization for purpose -> attempt -> revision -> slot.",
    )
    parser.add_argument("--root", default=".", help="Project root. Defaults to cwd.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser("init", help="Initialize organize.schema and AGENTS.md notice.")
    init_parser.add_argument(
        "--replace-legacy-text-schema",
        action="store_true",
        help="Archive a non-JSON legacy organize.schema before creating v2 JSON schema.",
    )
    init_parser.set_defaults(func=cmd_init)

    purpose_parser = subparsers.add_parser("purpose", help="Manage project purposes.")
    purpose_sub = purpose_parser.add_subparsers(dest="purpose_command", required=True)
    purpose_create = purpose_sub.add_parser("create", help="Create a numbered purpose.")
    purpose_create.add_argument("slug")
    purpose_create.add_argument("--title", required=True)
    purpose_create.add_argument("--description")
    purpose_create.set_defaults(func=cmd_purpose_create)
    purpose_list = purpose_sub.add_parser("list", help="List purposes.")
    purpose_list.set_defaults(func=cmd_purpose_list)

    attempt_parser = subparsers.add_parser("attempt", help="Manage attempts under a purpose.")
    attempt_sub = attempt_parser.add_subparsers(dest="attempt_command", required=True)
    attempt_create = attempt_sub.add_parser("create", help="Create a numbered attempt.")
    attempt_create.add_argument("purpose")
    attempt_create.add_argument("slug")
    attempt_create.add_argument("--hypothesis", required=True)
    attempt_create.set_defaults(func=cmd_attempt_create)
    attempt_list = attempt_sub.add_parser("list", help="List attempts under a purpose.")
    attempt_list.add_argument("purpose")
    attempt_list.set_defaults(func=cmd_attempt_list)

    revision_parser = subparsers.add_parser("revision", help="Manage revisions under an attempt.")
    revision_sub = revision_parser.add_subparsers(dest="revision_command", required=True)
    revision_create = revision_sub.add_parser(
        "create",
        help="Create a revision; optionally select work slots and JSON output.",
    )
    revision_create.add_argument("attempt_ref", help="<purpose>/<attempt>")
    revision_create.add_argument("slug")
    revision_create.add_argument("--type", required=True, choices=sorted(REVISION_TYPES))
    revision_create.add_argument("--reason", required=True)
    revision_create.add_argument("--action")
    revision_create.add_argument(
        "--slot",
        action="append",
        choices=sorted(SLOT_DIRS),
        help="Required slot; repeat for each slot needed. Omit for legacy all-slot creation.",
    )
    revision_create.add_argument(
        "--format",
        choices=["id", "json"],
        default="id",
        help="Output revision ID (default) or reusable work/slot JSON.",
    )
    revision_create.add_argument("--parent", action="append", help="Parent revision ref; may repeat.")
    revision_create.add_argument("--task-dir")
    revision_create.add_argument("--shape", choices=["single", "epic", "batch"])
    revision_create.set_defaults(func=cmd_revision_create)
    revision_list = revision_sub.add_parser("list", help="List revisions under an attempt.")
    revision_list.add_argument("attempt_ref", help="<purpose>/<attempt>")
    revision_list.set_defaults(func=cmd_revision_list)

    path_parser = subparsers.add_parser(
        "path",
        help="Query all registered slot paths, or selected slots in one call.",
    )
    path_parser.add_argument("revision_ref", help="<purpose>/<attempt>/<revision>")
    path_parser.add_argument(
        "--slot",
        action="append",
        choices=sorted(SLOT_DIRS),
        help="Select a slot; repeat for multiple slots. Omit to return all registered slots.",
    )
    path_parser.set_defaults(func=cmd_path)

    materialize_parser = subparsers.add_parser("materialize", help="Regenerate work view links and CLI manifest.")
    materialize_parser.add_argument("revision_ref", help="<purpose>/<attempt>/<revision>")
    materialize_parser.set_defaults(func=cmd_materialize)

    status_parser = subparsers.add_parser("status", help="Set purpose, attempt, or revision status.")
    status_parser.add_argument("ref")
    status_parser.add_argument("--status", required=True)
    status_parser.add_argument("--reason", required=True)
    status_parser.add_argument("--result", help="Explicit observed result for a revision.")
    status_parser.set_defaults(func=cmd_status)

    taskmaster_parser = subparsers.add_parser("taskmaster", help="Attach taskmaster truth artifacts.")
    taskmaster_sub = taskmaster_parser.add_subparsers(dest="taskmaster_command", required=True)
    taskmaster_attach = taskmaster_sub.add_parser("attach", help="Attach a .codex-tasks directory to a revision.")
    taskmaster_attach.add_argument("revision_ref", help="<purpose>/<attempt>/<revision>")
    taskmaster_attach.add_argument("--task-dir", required=True)
    taskmaster_attach.add_argument("--shape", required=True, choices=["single", "epic", "batch"])
    taskmaster_attach.set_defaults(func=cmd_taskmaster_attach)

    adopt_parser = subparsers.add_parser("adopt", help="Register a legacy path under a revision slot.")
    adopt_parser.add_argument("existing_path")
    adopt_parser.add_argument("--as", dest="revision_ref", required=True, help="<purpose>/<attempt>/<revision>")
    adopt_parser.add_argument("--slot", required=True, choices=sorted(SLOT_DIRS))
    adopt_parser.add_argument("--mode", default="link", choices=["link", "copy", "move"])
    adopt_parser.add_argument("--name")
    adopt_parser.add_argument("--reason", required=True)
    adopt_parser.set_defaults(func=cmd_adopt)

    check_parser = subparsers.add_parser("check", help="Validate schema, work views, manifests, and managed paths.")
    check_parser.add_argument("--strict", action="store_true", help="Scan filesystem for unmanaged/forbidden paths.")
    check_parser.set_defaults(func=cmd_check)

    export_parser = subparsers.add_parser("export", help="Export schema truth without creating another truth source.")
    export_sub = export_parser.add_subparsers(dest="export_command", required=True)
    export_markdown = export_sub.add_parser("markdown", help="Print a Why/Action/Result work story.")
    export_markdown.set_defaults(func=cmd_export_markdown)

    deprecated_create = subparsers.add_parser("create", help=argparse.SUPPRESS)
    deprecated_create.add_argument("kind", nargs="?")
    deprecated_create.add_argument("epic", nargs="?")
    deprecated_create.add_argument("task", nargs="?")
    deprecated_create.add_argument("revision", nargs="?")
    deprecated_create.add_argument("--description")
    deprecated_create.set_defaults(func=cmd_deprecated_create)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    mutating_commands = {
        cmd_init,
        cmd_purpose_create,
        cmd_attempt_create,
        cmd_revision_create,
        cmd_materialize,
        cmd_status,
        cmd_taskmaster_attach,
        cmd_adopt,
        cmd_deprecated_create,
    }
    try:
        with fileorg_lock(
            resolve_root(args.root),
            exclusive=args.func in mutating_commands,
        ):
            return args.func(args)
    except FileorgError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
