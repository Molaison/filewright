from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest


CLI = Path(__file__).resolve().parents[1] / "scripts" / "fileorg.py"
SPEC = importlib.util.spec_from_file_location("fileorg", CLI)
assert SPEC and SPEC.loader
fileorg = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = fileorg
SPEC.loader.exec_module(fileorg)


def run_cli(root: Path, *args: str) -> str:
    result = subprocess.run(
        [sys.executable, str(CLI), "--root", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def compact_operations(root: Path) -> list[dict]:
    schema_path = root / "organize.schema"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    operations = schema.pop("operations")
    schema["operation_count"] = len(operations)
    schema_path.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    sidecar = root / "organize.operations.jsonl"
    sidecar.write_text(
        "".join(json.dumps(record, sort_keys=True) + "\n" for record in operations),
        encoding="utf-8",
    )
    return operations


def read_sidecar(root: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in (root / "organize.operations.jsonl").read_text(encoding="utf-8").splitlines()
    ]


def assert_schema_rejected(root: Path, message: str) -> None:
    result = subprocess.run(
        [sys.executable, str(CLI), "--root", str(root), "purpose", "list"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert message in result.stderr


def test_compact_schema_writes_revision_status_and_taskmaster(tmp_path: Path) -> None:
    run_cli(tmp_path, "init")
    initial_operations = compact_operations(tmp_path)

    purpose = run_cli(tmp_path, "purpose", "create", "benchmark", "--title", "Benchmark")
    attempt = run_cli(
        tmp_path,
        "attempt",
        "create",
        purpose,
        "baseline",
        "--hypothesis",
        "Baseline benchmark",
    )
    revision = run_cli(
        tmp_path,
        "revision",
        "create",
        attempt,
        "initial",
        "--type",
        "trial",
        "--reason",
        "Initial benchmark",
    )
    run_cli(tmp_path, "status", revision, "--status", "running", "--reason", "Started")
    task_dir = tmp_path / ".codex-tasks" / "benchmark"
    task_dir.mkdir(parents=True)
    (task_dir / "TODO.csv").write_text("id,title\n1,run\n", encoding="utf-8")
    run_cli(
        tmp_path,
        "taskmaster",
        "attach",
        revision,
        "--task-dir",
        ".codex-tasks/benchmark",
        "--shape",
        "single",
    )

    schema = json.loads((tmp_path / "organize.schema").read_text(encoding="utf-8"))
    sidecar_records = read_sidecar(tmp_path)
    assert "operations" not in schema
    assert schema["operation_count"] == len(sidecar_records) == len(initial_operations) + 5
    assert [record["id"] for record in sidecar_records] == [
        f"op-{index:06d}" for index in range(1, len(sidecar_records) + 1)
    ]
    assert [record["operation"] for record in sidecar_records[-3:]] == [
        "revision_create",
        "status",
        "taskmaster_attach",
    ]


def test_embedded_operations_remain_usable(tmp_path: Path) -> None:
    run_cli(tmp_path, "init")
    run_cli(tmp_path, "purpose", "create", "embedded", "--title", "Embedded")

    schema = json.loads((tmp_path / "organize.schema").read_text(encoding="utf-8"))
    assert "operation_count" not in schema
    assert [record["operation"] for record in schema["operations"]] == ["init", "purpose_create"]
    assert not (tmp_path / "organize.operations.jsonl").exists()


@pytest.mark.parametrize(
    ("sidecar", "count", "message"),
    [
        (None, 1, "missing organize.operations.jsonl"),
        ("not-json\n", 1, "is not JSON"),
        ('{"id":"op-000001"}\n', 2, "does not match"),
        ('{"id":"op-000002"}\n', 1, "!= expected"),
    ],
)
def test_compact_schema_rejects_invalid_sidecar(
    tmp_path: Path, sidecar: str | None, count: int, message: str
) -> None:
    run_cli(tmp_path, "init")
    compact_operations(tmp_path)
    schema_path = tmp_path / "organize.schema"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    schema["operation_count"] = count
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    sidecar_path = tmp_path / "organize.operations.jsonl"
    if sidecar is None:
        sidecar_path.unlink()
    else:
        sidecar_path.write_text(sidecar, encoding="utf-8")
    assert_schema_rejected(tmp_path, message)


def test_embedded_operations_reject_malformed_record_and_id_gap(tmp_path: Path) -> None:
    run_cli(tmp_path, "init")
    schema_path = tmp_path / "organize.schema"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    schema["operations"].append("not-an-object")
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    assert_schema_rejected(tmp_path, "must contain a JSON object")

    schema["operations"][-1] = {"id": "op-000003"}
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    assert_schema_rejected(tmp_path, "!= expected")


def test_compact_schema_failure_restores_exact_sidecar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_cli(tmp_path, "init")
    compact_operations(tmp_path)
    schema_before = (tmp_path / "organize.schema").read_bytes()
    sidecar_before = (tmp_path / "organize.operations.jsonl").read_bytes()
    data = fileorg.read_schema(tmp_path)
    fileorg.add_operation(data, "test_commit")

    def fail_schema_write(path: Path, data: dict) -> None:
        raise OSError("injected schema failure")

    monkeypatch.setattr(fileorg, "atomic_write_json", fail_schema_write)
    with pytest.raises(fileorg.FileorgError, match="prior files were restored"):
        fileorg.write_schema(tmp_path, data)
    assert (tmp_path / "organize.schema").read_bytes() == schema_before
    assert (tmp_path / "organize.operations.jsonl").read_bytes() == sidecar_before


def test_compact_sidecar_failure_leaves_schema_and_sidecar_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_cli(tmp_path, "init")
    compact_operations(tmp_path)
    schema_before = (tmp_path / "organize.schema").read_bytes()
    sidecar_before = (tmp_path / "organize.operations.jsonl").read_bytes()
    data = fileorg.read_schema(tmp_path)
    fileorg.add_operation(data, "test_commit")

    def fail_sidecar_append(root: Path, start_count: int, records: list[dict]) -> None:
        raise OSError("injected sidecar failure")

    monkeypatch.setattr(fileorg, "append_compact_operations", fail_sidecar_append)
    with pytest.raises(fileorg.FileorgError, match="prior files were restored"):
        fileorg.write_schema(tmp_path, data)
    assert (tmp_path / "organize.schema").read_bytes() == schema_before
    assert (tmp_path / "organize.operations.jsonl").read_bytes() == sidecar_before


def test_revision_schema_failure_removes_new_unregistered_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_cli(tmp_path, "init")
    purpose = run_cli(tmp_path, "purpose", "create", "benchmark", "--title", "Benchmark")
    attempt = run_cli(tmp_path, "attempt", "create", purpose, "baseline", "--hypothesis", "Baseline")
    original_atomic_write_json = fileorg.atomic_write_json

    def fail_schema_write(path: Path, data: dict) -> None:
        if path.name == fileorg.SCHEMA_NAME:
            raise OSError("injected schema failure")
        original_atomic_write_json(path, data)

    monkeypatch.setattr(fileorg, "atomic_write_json", fail_schema_write)
    args = fileorg.build_parser().parse_args(
        ["--root", str(tmp_path), "revision", "create", attempt, "initial", "--type", "trial", "--reason", "test"]
    )
    with pytest.raises(fileorg.FileorgError, match="prior files were restored"):
        args.func(args)
    assert not any((tmp_path / slot / purpose / "01_baseline" / "01_initial").exists() for slot in fileorg.SLOT_DIRS)
    assert not (tmp_path / "work" / purpose / "01_baseline" / "01_initial").exists()


def test_mutating_command_waits_for_fileorg_lock(tmp_path: Path) -> None:
    run_cli(tmp_path, "init")
    lock_path = tmp_path / "archive" / "fileorg" / ".fileorg.lock"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, pathlib, sys, time; "
            "p = pathlib.Path(sys.argv[1]); p.parent.mkdir(parents=True, exist_ok=True); "
            "h = p.open('a+'); fcntl.flock(h, fcntl.LOCK_EX); print('locked', flush=True); time.sleep(0.35)",
            str(lock_path),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout and holder.stdout.readline().strip() == "locked"
    start = time.monotonic()
    run_cli(tmp_path, "purpose", "create", "locked", "--title", "Locked")
    assert time.monotonic() - start >= 0.25
    assert holder.wait(timeout=2) == 0
