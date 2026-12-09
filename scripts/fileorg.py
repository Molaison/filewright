#!/usr/bin/env python3
"""Allocate and find revision artifact slots in a Filewright project."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_NAME = "organize.schema"
FORMAT = "filewright/1"
WORK_ROOT = "work"
MANIFEST_VERSION = 1
SLOT_DIRS = {name: name for name in (
    "inputs", "config", "runs", "analysis", "logs", "scratch", "publish"
)}
BASE_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
PURPOSE_ID_RE = re.compile(r"^\d{3}_[a-z][a-z0-9_-]*$")
ATTEMPT_REVISION_ID_RE = re.compile(r"^\d{2}_[a-z][a-z0-9_-]*$")


class FileorgError(Exception):
    """Visible CLI error."""


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def fail(message: str) -> None:
    raise FileorgError(message)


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


def slot_relpath(slot: str, purpose: str, attempt: str, revision: str) -> str:
    return str(Path(SLOT_DIRS[slot]) / purpose / attempt / revision)


def work_relpath(purpose: str, attempt: str, revision: str) -> str:
    return str(Path(WORK_ROOT) / purpose / attempt / revision)


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    encoded = json.dumps(data, indent=2, sort_keys=True) + "\n"
    atomic_write_bytes(path, encoded.encode("utf-8"))


def atomic_write_bytes(path: Path, data: bytes) -> None:
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as handle:
            temp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.replace(path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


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


def build_manifest(data: dict[str, Any], revision: dict[str, Any]) -> dict[str, Any]:
    purpose = data["purposes"][revision["purpose"]]
    attempt = data["attempts"][revision["attempt_id"]]
    slots = {
        slot: {
            "path": rel,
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
    }


def read_object(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        fail(f"Expected a regular file, not a symlink: {path}")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        fail(f"Expected a JSON object in {path}")
    return value


def read_schema(root: Path) -> dict[str, Any]:
    path = root / SCHEMA_NAME
    if not path.exists():
        fail(f"No {SCHEMA_NAME} at {root}; check --root or run fileorg init.")
    data = read_object(path)
    if data.get("format") != FORMAT:
        fail(f"Unrecognized project format in {path}; leaving it unchanged.")
    for table in ("purposes", "attempts", "revisions"):
        if not isinstance(data.get(table), dict):
            fail(f"Missing or invalid {table} table in {path}")
    return data


def init(root: Path) -> None:
    path = root / SCHEMA_NAME
    if path.exists() or path.is_symlink():
        check_records(read_schema(root))  # Never replace an unrelated project index.
    else:
        for name in (*SLOT_DIRS, WORK_ROOT):
            if os.path.lexists(root / name):
                fail(f"Cannot initialize over existing {name}/; choose a new project root.")
        atomic_write_json(path, {
            "format": FORMAT, "purposes": {}, "attempts": {}, "revisions": {},
        })
    print(f"Initialized {SCHEMA_NAME}")


def create_purpose(root: Path, data: dict, args: argparse.Namespace) -> None:
    number = next_number(list(data["purposes"].values()), 3)
    pid = purpose_id(number, args.slug)
    data["purposes"][pid] = {
        "id": pid, "number": number, "title": args.title,
        "description": args.description, "status": "active",
    }
    atomic_write_json(root / SCHEMA_NAME, data)
    print(pid)


def create_attempt(root: Path, data: dict, args: argparse.Namespace) -> None:
    if args.purpose not in data["purposes"]:
        fail(f"Unknown purpose: {args.purpose}")
    siblings = [a for a in data["attempts"].values() if a["purpose"] == args.purpose]
    number = next_number(siblings, 2)
    aid = f"{args.purpose}/{attempt_or_revision_id(number, args.slug)}"
    data["attempts"][aid] = {
        "id": aid, "purpose": args.purpose, "number": number,
        "hypothesis": args.hypothesis, "status": "active",
    }
    atomic_write_json(root / SCHEMA_NAME, data)
    print(aid)


def real_directory(path: Path) -> bool:
    return path.is_dir() and path.resolve() == path


def new_directory(root: Path, relative: str, rollback: ExitStack) -> Path:
    """Allocate a new leaf; share existing ancestors but never follow symlinks."""
    path = root / relative
    if os.path.lexists(path):
        fail(f"Path already exists; refusing to adopt or overwrite {path}")
    parent = root
    for name in Path(relative).parts:
        parent = parent / name
        if not os.path.lexists(parent):
            parent.mkdir()
            rollback.callback(parent.rmdir)
        elif not real_directory(parent):
            fail(f"Expected a project directory, not a file or symlink: {parent}")
    return path


def allocate_slots(root: Path, data: dict, record: dict, slots: list[str], *, new: bool) -> None:
    rid = record["id"]
    work = root / record["work_path"]
    manifest = work / "manifest.json"
    if len(set(slots)) != len(slots) or set(slots).intersection(record["slots"]):
        fail(f"Duplicate or already allocated slot for {rid}")
    if not new:
        check_revision(root, data, record)
    with ExitStack() as rollback:
        if new:
            new_directory(root, record["work_path"], rollback)
        for slot in slots:
            relative = slot_relpath(slot, *rid.split("/"))
            target = new_directory(root, relative, rollback)
            link = work / slot
            link.symlink_to(os.path.relpath(target, work))
            rollback.callback(link.unlink)
            record["slots"][slot] = relative

        if new:
            rollback.callback(manifest.unlink, missing_ok=True)
        else:
            rollback.callback(atomic_write_bytes, manifest, manifest.read_bytes())
        atomic_write_json(manifest, build_manifest(data, record))
        atomic_write_json(root / SCHEMA_NAME, data)
        rollback.pop_all()


def create_revision(root: Path, data: dict, args: argparse.Namespace) -> None:
    if args.attempt not in data["attempts"]:
        fail(f"Unknown attempt: {args.attempt}")
    siblings = [r for r in data["revisions"].values() if r["attempt_id"] == args.attempt]
    number = next_number(siblings, 2)
    name = attempt_or_revision_id(number, args.slug)
    pid, attempt = args.attempt.split("/")
    rid = f"{args.attempt}/{name}"
    record = {
        "id": rid, "purpose": pid, "attempt_id": args.attempt, "number": number,
        "type": args.type, "status": "planned", "reason": args.reason,
        "action": args.action, "slots": {}, "work_path": work_relpath(pid, attempt, name),
    }
    data["revisions"][rid] = record
    allocate_slots(root, data, record, args.slot, new=True)
    print_receipt(root, record, args.format)


def add_slot(root: Path, data: dict, args: argparse.Namespace) -> None:
    if args.revision not in data["revisions"]:
        fail(f"Unknown revision: {args.revision}")
    record = data["revisions"][args.revision]
    allocate_slots(root, data, record, args.slot, new=False)
    print_receipt(root, record, args.format)


def print_receipt(root: Path, record: dict, output_format: str) -> None:
    if output_format == "json":
        print(json.dumps(revision_creation_output(root, record), sort_keys=True))
    else:
        print(record["id"])


def check_records(data: dict) -> None:
    """Validate IDs, parent references and all paths before using them."""
    for depth, table in enumerate(("purposes", "attempts", "revisions"), start=1):
        for identifier, record in data[table].items():
            parts = identifier.split("/")
            if (len(parts) != depth or not PURPOSE_ID_RE.fullmatch(parts[0])
                    or not all(ATTEMPT_REVISION_ID_RE.fullmatch(p) for p in parts[1:])):
                fail(f"Invalid {table} ID: {identifier}")
            if not isinstance(record, dict) or record.get("id") != identifier:
                fail(f"Key/ID mismatch for {identifier}")
            if record.get("number") != int(parts[-1].split("_", 1)[0]):
                fail(f"Incorrect sequence number for {identifier}")
            if depth >= 2 and (record.get("purpose") != parts[0] or parts[0] not in data["purposes"]):
                fail(f"Invalid purpose for {identifier}")
            if depth == 3:
                parent = "/".join(parts[:2])
                if record.get("attempt_id") != parent or parent not in data["attempts"]:
                    fail(f"Invalid attempt for {identifier}")
                if record.get("work_path") != work_relpath(*parts):
                    fail(f"Incorrect work path for {identifier}")
                if not isinstance(record.get("slots"), dict):
                    fail(f"Invalid slots for {identifier}")
                for slot, rel in record["slots"].items():
                    if slot not in SLOT_DIRS or rel != slot_relpath(slot, *parts):
                        fail(f"Invalid slot {slot!r} for {identifier}")


def check_revision(root: Path, data: dict, record: dict) -> None:
    work = root / record["work_path"]
    if not real_directory(work):
        fail(f"Missing or invalid work directory: {work}")
    manifest = read_object(work / "manifest.json")
    expected = build_manifest(data, record)
    for obj in (expected, manifest):
        obj.pop("generated_at", None)
    if manifest != expected:
        fail(f"Manifest differs from {SCHEMA_NAME}: {work}")
    for slot, rel in record["slots"].items():
        target = root / rel
        link = work / slot
        if not real_directory(target):
            fail(f"Missing or invalid slot directory: {target}")
        if not link.is_symlink() or os.readlink(link) != os.path.relpath(target, work):
            fail(f"Missing or incorrect slot link: {link}")


def check_tree(root: Path, data: dict) -> None:
    """Inspect the three managed ID levels, never artifact contents."""
    for role in (*SLOT_DIRS, WORK_ROOT):
        base = root / role
        if not os.path.lexists(base):
            continue
        if not real_directory(base):
            fail(f"Invalid managed directory: {base}")
        expected = set()
        for rid, record in data["revisions"].items():
            if role == WORK_ROOT or role in record["slots"]:
                leaf = base / rid
                expected.update((leaf, leaf.parent, leaf.parent.parent))
        parents = [base]
        for _ in range(3):
            children = []
            for parent in parents:
                for child in parent.iterdir():
                    if child not in expected or not real_directory(child):
                        fail(f"Unregistered or invalid managed path: {child}")
                    children.append(child)
            parents = children


def check(root: Path, data: dict, args: argparse.Namespace) -> None:
    for record in data["revisions"].values():
        check_revision(root, data, record)
    if args.strict:
        check_tree(root, data)
    print("OK")


def query(root: Path, data: dict, args: argparse.Namespace) -> None:
    hits = []
    terms = [term.casefold() for term in args.terms]
    for rid, revision in data["revisions"].items():
        purpose = data["purposes"][revision["purpose"]]
        attempt = data["attempts"][revision["attempt_id"]]
        fields = [rid, purpose["title"], purpose["description"], attempt["hypothesis"],
                  revision["reason"], revision["action"], revision["type"], revision["status"]]
        text = "\n".join(fields).casefold()
        if all(term in text for term in terms):
            hits.append({
                "revision": rid, "purpose_title": purpose["title"], "hypothesis": attempt["hypothesis"],
                "reason": revision["reason"], "action": revision["action"],
                "work_path": str(root / revision["work_path"]),
                "slots": {slot: str(root / rel) for slot, rel in revision["slots"].items()},
            })
    if args.format == "json":
        print(json.dumps({"hits": hits}, ensure_ascii=False))
    else:
        for hit in hits:
            print(f"{hit['revision']}\t{Path(hit['work_path']).relative_to(root)}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fileorg", description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."), help="Project directory (default: current directory)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Initialize one project without moving any files.")

    purpose = commands.add_parser("purpose", help="Record the question or deliverable.")
    create = purpose.add_subparsers(required=True).add_parser("create")
    create.add_argument("slug")
    create.add_argument("--title", required=True)
    create.add_argument("--description", default="")
    create.set_defaults(run=create_purpose)

    attempt = commands.add_parser("attempt", help="Record a strategy under a purpose.")
    create = attempt.add_subparsers(required=True).add_parser("create")
    create.add_argument("purpose", metavar="PURPOSE_ID")
    create.add_argument("slug")
    create.add_argument("--hypothesis", required=True)
    create.set_defaults(run=create_attempt)

    revision = commands.add_parser("revision", help="Allocate a work view and artifact slots.")
    actions = revision.add_subparsers(required=True)
    create = actions.add_parser("create", help="Allocate a numbered revision under an attempt.")
    create.add_argument("attempt", metavar="ATTEMPT_ID")
    create.add_argument("slug")
    create.add_argument("--type", choices=("trial", "debug", "fix", "aggregate", "publish"), default="trial")
    create.add_argument("--reason", default="")
    create.add_argument("--action", default="")
    create.set_defaults(run=create_revision)

    add = actions.add_parser("add-slot", help="Add an artifact role to existing work.")
    add.add_argument("revision", metavar="REVISION_ID")
    add.set_defaults(run=add_slot)
    for sub in (create, add):
        sub.add_argument("--slot", action="append", choices=sorted(SLOT_DIRS), default=[],
                         required=sub is add, help="Artifact role; repeat for multiple slots.")
        sub.add_argument("--format", choices=("id", "json"), default="id")

    validate = commands.add_parser("check", help="Check registered work views, manifests and links.")
    validate.add_argument("--strict", action="store_true", help="Also reject unregistered managed paths.")
    validate.set_defaults(run=check)

    search = commands.add_parser("query", help="Find revisions matching every keyword in the project index.")
    search.add_argument("terms", nargs="+")
    search.add_argument("--format", choices=("text", "json"), default="text",
                        help="Text lists project-relative paths; JSON includes absolute paths.")
    search.set_defaults(run=query)
    return parser


@contextmanager
def project_lock(root: Path, *, exclusive: bool):
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        os.close(descriptor)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        root = args.root.expanduser().resolve()
        if args.command == "init":
            root.mkdir(parents=True, exist_ok=True)
        with project_lock(root, exclusive=args.command not in {"check", "query"}):
            if args.command == "init":
                init(root)
            else:
                data = read_schema(root)
                check_records(data)
                if hasattr(args, "slug"):
                    validate_base_slug("slug", args.slug)
                for name in ("title", "description", "hypothesis", "action", "reason"):
                    validate_narrative_scalar(name, getattr(args, name, None))
                args.run(root, data, args)
        return 0
    except (FileorgError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"fileorg: {exc}", file=sys.stderr)
        return 1 if args.command == "check" else 2


if __name__ == "__main__":
    raise SystemExit(main())
