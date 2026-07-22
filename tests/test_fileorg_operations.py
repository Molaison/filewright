from __future__ import annotations

import importlib.util
import fcntl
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


def inject_schema_commit_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    original_atomic_write_json = fileorg.atomic_write_json

    def fail_schema_write(path: Path, data: dict) -> None:
        if path.name == fileorg.SCHEMA_NAME:
            raise OSError("injected schema failure")
        original_atomic_write_json(path, data)

    monkeypatch.setattr(fileorg, "atomic_write_json", fail_schema_write)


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
        "--action",
        "Run benchmark",
        "--slot",
        "runs",
    )
    run_cli(tmp_path, "status", revision, "--status", "running", "--reason", "Started")
    task_dir = tmp_path / ".codex-tasks" / "benchmark"
    task_dir.mkdir(parents=True)
    (task_dir / "TODO.csv").write_text(
        "id,title,status\n1,run,TODO\n", encoding="utf-8"
    )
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
        (
            '{"id":"op-000001","timestamp":"2026-07-22T00:00:00+00:00",'
            '"operation":"init"}\n',
            2,
            "does not match",
        ),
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


@pytest.mark.parametrize("writer", ["bytes", "json"])
def test_atomic_replace_failure_preserves_old_file_without_temp_residue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    writer: str,
) -> None:
    target = tmp_path / "target"
    original = b"original bytes\n"
    target.write_bytes(original)
    paths_before = set(tmp_path.iterdir())

    def fail_replace(self: Path, destination: Path) -> Path:
        raise OSError(f"injected replace failure: {self} -> {destination}")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError, match="injected replace failure"):
        if writer == "bytes":
            fileorg.atomic_write_bytes(target, b"new bytes\n")
        else:
            fileorg.atomic_write_json(target, {"value": "new"})

    assert target.read_bytes() == original
    assert set(tmp_path.iterdir()) == paths_before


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
        [
            "--root",
            str(tmp_path),
            "revision",
            "create",
            attempt,
            "initial",
            "--type",
            "trial",
            "--reason",
            "test",
            "--action",
            "Run test",
            "--slot",
            "runs",
        ]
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


def create_attempt(root: Path) -> tuple[str, str]:
    purpose = run_cli(root, "purpose", "create", "benchmark", "--title", "Benchmark goal")
    attempt = run_cli(
        root,
        "attempt",
        "create",
        purpose,
        "baseline",
        "--hypothesis",
        "A focused baseline will answer the question",
    )
    return purpose, attempt


def create_work(root: Path, attempt: str, slug: str, *extra: str) -> dict:
    return json.loads(
        run_cli(
            root,
            "revision",
            "create",
            attempt,
            slug,
            "--type",
            "trial",
            "--reason",
            f"Why {slug}",
            "--action",
            f"Run {slug}",
            "--format",
            "json",
            *extra,
        )
    )


@pytest.mark.parametrize("command", ["materialize", "status", "taskmaster_attach"])
def test_existing_revision_schema_failure_restores_materialization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    run_cli(tmp_path, "init")
    _, attempt = create_attempt(tmp_path)
    output = create_work(tmp_path, attempt, "transaction", "--slot", "runs")
    revision = output["revision"]
    work_path = Path(output["work_path"]["absolute_path"])
    slot_path = Path(output["slots"]["runs"]["absolute_path"])
    manifest_path = Path(output["manifest_path"]["absolute_path"])
    readme_path = work_path / "README.md"
    manifest_before = b"original manifest bytes\n"
    readme_before = b"original readme bytes\n"
    manifest_path.write_bytes(manifest_before)
    readme_path.write_bytes(readme_before)
    (work_path / "runs").unlink()
    slot_path.rmdir()

    if command == "materialize":
        command_args = ["materialize", revision]
    elif command == "status":
        command_args = [
            "status",
            revision,
            "--status",
            "running",
            "--reason",
            "Start transaction test",
        ]
    else:
        task_dir = tmp_path / ".codex-tasks" / "transaction"
        task_dir.mkdir(parents=True)
        (task_dir / "TODO.csv").write_text(
            "id,title,status\n1,run,TODO\n", encoding="utf-8"
        )
        command_args = [
            "taskmaster",
            "attach",
            revision,
            "--task-dir",
            ".codex-tasks/transaction",
            "--shape",
            "single",
        ]

    schema_before = (tmp_path / "organize.schema").read_bytes()
    inject_schema_commit_failure(monkeypatch)
    args = fileorg.build_parser().parse_args(["--root", str(tmp_path), *command_args])
    with pytest.raises(fileorg.FileorgError, match="prior files were restored"):
        args.func(args)

    assert (tmp_path / "organize.schema").read_bytes() == schema_before
    assert manifest_path.read_bytes() == manifest_before
    assert readme_path.read_bytes() == readme_before
    assert not slot_path.exists()
    assert not (work_path / "runs").exists()
    assert work_path.is_dir()


@pytest.mark.parametrize("mode", ["link", "copy", "move"])
def test_adopt_schema_failure_restores_transfer_and_materialization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    run_cli(tmp_path, "init")
    _, attempt = create_attempt(tmp_path)
    output = create_work(tmp_path, attempt, "adopt_transaction", "--slot", "analysis")
    revision = output["revision"]
    work_path = Path(output["work_path"]["absolute_path"])
    slot_path = Path(output["slots"]["analysis"]["absolute_path"])
    manifest_path = Path(output["manifest_path"]["absolute_path"])
    readme_path = work_path / "README.md"
    manifest_before = b"original adopt manifest bytes\n"
    readme_before = b"original adopt readme bytes\n"
    manifest_path.write_bytes(manifest_before)
    readme_path.write_bytes(readme_before)
    (work_path / "analysis").unlink()
    slot_path.rmdir()

    source = tmp_path / "data" / f"source_{mode}"
    source.mkdir(parents=True)
    payload = b"validated payload\n"
    (source / "result.txt").write_bytes(payload)
    dest = slot_path / "adopted_asset"
    schema_before = (tmp_path / "organize.schema").read_bytes()

    inject_schema_commit_failure(monkeypatch)
    args = fileorg.build_parser().parse_args(
        [
            "--root",
            str(tmp_path),
            "adopt",
            str(source),
            "--as",
            revision,
            "--slot",
            "analysis",
            "--mode",
            mode,
            "--name",
            "adopted_asset",
            "--reason",
            "Exercise rollback",
        ]
    )
    with pytest.raises(fileorg.FileorgError, match="prior files were restored"):
        args.func(args)

    assert (tmp_path / "organize.schema").read_bytes() == schema_before
    assert source.is_dir()
    assert (source / "result.txt").read_bytes() == payload
    assert not dest.exists()
    assert not slot_path.exists()
    assert not (work_path / "analysis").exists()
    assert manifest_path.read_bytes() == manifest_before
    assert readme_path.read_bytes() == readme_before


def test_adopt_reports_rollback_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_cli(tmp_path, "init")
    _, attempt = create_attempt(tmp_path)
    output = create_work(tmp_path, attempt, "rollback_failure", "--slot", "analysis")
    revision = output["revision"]
    source = tmp_path / "data" / "rollback_source"
    source.mkdir(parents=True)
    (source / "result.txt").write_text("payload\n", encoding="utf-8")
    dest = Path(output["slots"]["analysis"]["absolute_path"]) / "rollback_asset"

    inject_schema_commit_failure(monkeypatch)
    original_move = fileorg.shutil.move

    def fail_move_back(source_path: str, dest_path: str) -> str:
        if Path(source_path) == dest and Path(dest_path) == source:
            raise OSError("injected rollback failure")
        return original_move(source_path, dest_path)

    monkeypatch.setattr(fileorg.shutil, "move", fail_move_back)
    args = fileorg.build_parser().parse_args(
        [
            "--root",
            str(tmp_path),
            "adopt",
            str(source),
            "--as",
            revision,
            "--slot",
            "analysis",
            "--mode",
            "move",
            "--name",
            "rollback_asset",
            "--reason",
            "Expose rollback failure",
        ]
    )
    with pytest.raises(fileorg.FileorgError, match="rollback failed.*injected rollback failure"):
        args.func(args)


def test_check_rejects_complete_manifest_drift(tmp_path: Path) -> None:
    run_cli(tmp_path, "init")
    _, attempt = create_attempt(tmp_path)
    output = create_work(tmp_path, attempt, "manifest_drift", "--slot", "runs")
    manifest_path = Path(output["manifest_path"]["absolute_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["revision"]["status"] = "running"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(CLI), "--root", str(tmp_path), "check"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "manifest content does not match organize.schema" in result.stderr


def test_compact_reader_waits_for_complete_writer_commit(tmp_path: Path) -> None:
    run_cli(tmp_path, "init")
    compact_operations(tmp_path)
    schema_path = tmp_path / "organize.schema"
    sidecar_path = tmp_path / "organize.operations.jsonl"
    lock_path = tmp_path / "archive" / "fileorg" / ".fileorg.lock"
    reader: subprocess.Popen[str] | None = None
    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        with sidecar_path.open("a", encoding="utf-8") as sidecar:
            sidecar.write(
                json.dumps(
                    {
                        "id": "op-000002",
                        "timestamp": "2026-07-22T00:00:00+00:00",
                        "operation": "materialize",
                        "revision": "test",
                    },
                    sort_keys=True,
                )
                + "\n"
            )
            sidecar.flush()
        reader = subprocess.Popen(
            [sys.executable, str(CLI), "--root", str(tmp_path), "export", "markdown"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.2)
        assert reader.poll() is None
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        schema["operation_count"] = 2
        schema_path.write_text(
            json.dumps(schema, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)

    assert reader is not None
    stdout, stderr = reader.communicate(timeout=3)
    assert reader.returncode == 0, stderr
    assert "# File-organize Work Story" in stdout
    assert "does not match" not in stderr


def test_legacy_revision_create_keeps_id_output_and_all_slots(tmp_path: Path) -> None:
    run_cli(tmp_path, "init")
    _, attempt = create_attempt(tmp_path)

    revision = run_cli(
        tmp_path,
        "revision",
        "create",
        attempt,
        "legacy_call",
        "--type",
        "trial",
        "--reason",
        "Original invocation contract",
    )

    assert revision == "001_benchmark/01_baseline/01_legacy_call"
    schema = json.loads((tmp_path / "organize.schema").read_text(encoding="utf-8"))
    record = schema["revisions"][revision]
    assert set(record["slots"]) == set(fileorg.SLOT_DIRS)
    assert "action" not in record
    assert "result" not in record
    work_path = tmp_path / record["work_path"]
    for slot, relative_path in record["slots"].items():
        assert (tmp_path / relative_path).is_dir()
        assert (work_path / slot).is_symlink()
    manifest = json.loads((work_path / "manifest.json").read_text(encoding="utf-8"))
    assert "action" not in manifest["revision"]
    assert "result" not in manifest["revision"]
    assert len(json.loads(run_cli(tmp_path, "path", revision))["slots"]) == 7
    story = run_cli(tmp_path, "export", "markdown")
    assert story.count("_Not recorded (legacy schema v2 record)._") == 3


@pytest.mark.parametrize("compact", [False, True])
def test_work_create_only_materializes_selected_slots_and_returns_paths(
    tmp_path: Path, compact: bool
) -> None:
    run_cli(tmp_path, "init")
    if compact:
        compact_operations(tmp_path)
    purpose, attempt = create_attempt(tmp_path)

    output = create_work(
        tmp_path,
        attempt,
        "focused_run",
        "--slot",
        "runs",
        "--slot",
        "logs",
    )
    revision = output["revision"]
    revision_name = revision.rsplit("/", 1)[1]
    work_path = Path(output["work_path"]["absolute_path"])

    assert set(output) == {"manifest_path", "revision", "slots", "work_path"}
    assert set(output["slots"]) == {"runs", "logs"}
    assert output["manifest_path"] == {
        "relative_path": str(
            Path("work") / purpose / "01_baseline" / revision_name / "manifest.json"
        ),
        "absolute_path": str(work_path / "manifest.json"),
    }
    assert Path(output["manifest_path"]["absolute_path"]).is_file()
    assert work_path.is_dir()
    for slot in fileorg.SLOT_DIRS:
        slot_path = tmp_path / slot / purpose / "01_baseline" / revision_name
        if slot in {"runs", "logs"}:
            assert slot_path.is_dir()
            assert Path(output["slots"][slot]["absolute_path"]) == slot_path
            assert output["slots"][slot]["relative_path"] == str(
                slot_path.relative_to(tmp_path)
            )
            assert (work_path / slot).is_symlink()
        else:
            assert not slot_path.exists()
            assert not (work_path / slot).exists()

    assert (
        run_cli(tmp_path, "path", revision, "--slot", "runs")
        == output["slots"]["runs"]["absolute_path"]
    )
    missing = subprocess.run(
        [
            sys.executable,
            str(CLI),
            "--root",
            str(tmp_path),
            "path",
            revision,
            "--slot",
            "analysis",
        ],
        capture_output=True,
        text=True,
    )
    assert missing.returncode == 2
    assert "was not allocated" in missing.stderr
    mixed = subprocess.run(
        [
            sys.executable,
            str(CLI),
            "--root",
            str(tmp_path),
            "path",
            revision,
            "--slot",
            "runs",
            "--slot",
            "analysis",
        ],
        capture_output=True,
        text=True,
    )
    assert mixed.returncode == 2
    assert mixed.stdout == ""
    assert "Slot 'analysis' was not allocated" in mixed.stderr
    assert run_cli(tmp_path, "check", "--strict") == "OK"


def test_path_bulk_query_replaces_seven_single_slot_calls(tmp_path: Path) -> None:
    run_cli(tmp_path, "init")
    _, attempt = create_attempt(tmp_path)
    slot_args = tuple(
        argument
        for slot in fileorg.SLOT_DIRS
        for argument in ("--slot", slot)
    )
    output = create_work(tmp_path, attempt, "all_slots", *slot_args)
    revision = output["revision"]

    all_paths = json.loads(run_cli(tmp_path, "path", revision))
    assert all_paths["revision"] == revision
    assert all_paths["work_path"] == output["work_path"]
    assert all_paths["slots"] == output["slots"]
    assert all_paths["work_path"] == {
        "relative_path": "work/001_benchmark/01_baseline/01_all_slots",
        "absolute_path": str(
            tmp_path / "work" / "001_benchmark" / "01_baseline" / "01_all_slots"
        ),
    }
    assert list(all_paths["slots"]) == sorted(fileorg.SLOT_DIRS)
    for slot in fileorg.SLOT_DIRS:
        relative = f"{slot}/001_benchmark/01_baseline/01_all_slots"
        assert all_paths["slots"][slot] == {
            "relative_path": relative,
            "absolute_path": str(tmp_path / relative),
        }

    selected = json.loads(
        run_cli(
            tmp_path,
            "path",
            revision,
            "--slot",
            "runs",
            "--slot",
            "logs",
        )
    )
    assert set(selected["slots"]) == {"runs", "logs"}

    publish_path = Path(all_paths["slots"]["publish"]["absolute_path"])
    publish_path.rmdir()
    missing = subprocess.run(
        [sys.executable, str(CLI), "--root", str(tmp_path), "path", revision],
        capture_output=True,
        text=True,
    )
    assert missing.returncode == 2
    assert missing.stdout == ""
    assert "Slot paths are missing" in missing.stderr
    assert str(publish_path) in missing.stderr


@pytest.mark.parametrize("compact", [False, True])
def test_work_create_attaches_taskmaster_and_invalid_attachment_rolls_back(
    tmp_path: Path, compact: bool
) -> None:
    run_cli(tmp_path, "init")
    if compact:
        compact_operations(tmp_path)
    _, attempt = create_attempt(tmp_path)
    task_dir = tmp_path / ".codex-tasks" / "benchmark"
    task_dir.mkdir(parents=True)
    (task_dir / "SPEC.md").write_text("# Benchmark\n", encoding="utf-8")
    (task_dir / "TODO.csv").write_text(
        "id,title,status\n1,run,TODO\n", encoding="utf-8"
    )
    (task_dir / "STORY.md").write_text("# Generated task story\n", encoding="utf-8")

    output = create_work(
        tmp_path,
        attempt,
        "attached",
        "--slot",
        "analysis",
        "--task-dir",
        ".codex-tasks/benchmark",
        "--shape",
        "single",
    )
    schema = json.loads((tmp_path / "organize.schema").read_text(encoding="utf-8"))
    record = schema["revisions"][output["revision"]]
    manifest = json.loads(
        Path(output["manifest_path"]["absolute_path"]).read_text(encoding="utf-8")
    )
    assert record["taskmaster"]["task_dir"] == ".codex-tasks/benchmark"
    assert record["taskmaster"]["shape"] == "single"
    assert record["taskmaster"]["truth_files"] == ["SPEC.md", "TODO.csv"]
    assert manifest["taskmaster"] == record["taskmaster"]
    operations = read_sidecar(tmp_path) if compact else schema["operations"]
    assert [operation["operation"] for operation in operations[-2:]] == [
        "revision_create",
        "taskmaster_attach",
    ]

    (tmp_path / ".codex-tasks" / "empty").mkdir()
    schema_before = (tmp_path / "organize.schema").read_bytes()
    sidecar_before = (
        (tmp_path / "organize.operations.jsonl").read_bytes() if compact else None
    )
    for task_name, expected_error in (
        ("empty", "No taskmaster truth files found"),
        ("missing", "taskmaster task directory does not exist"),
    ):
        failed = subprocess.run(
            [
                sys.executable,
                str(CLI),
                "--root",
                str(tmp_path),
                "revision",
                "create",
                attempt,
                f"invalid_{task_name}",
                "--type",
                "trial",
                "--reason",
                "Invalid taskmaster input",
                "--action",
                "Run invalid work",
                "--slot",
                "runs",
                "--task-dir",
                f".codex-tasks/{task_name}",
                "--shape",
                "single",
            ],
            capture_output=True,
            text=True,
        )
        assert failed.returncode == 2
        assert expected_error in failed.stderr
        assert (tmp_path / "organize.schema").read_bytes() == schema_before
        if compact:
            assert (tmp_path / "organize.operations.jsonl").read_bytes() == sidecar_before
        revision_name = f"02_invalid_{task_name}"
        for slot in fileorg.SLOT_DIRS:
            assert not (
                tmp_path / slot / "001_benchmark" / "01_baseline" / revision_name
            ).exists()
        assert not (
            tmp_path / "work" / "001_benchmark" / "01_baseline" / revision_name
        ).exists()


@pytest.mark.parametrize(
    ("payload", "expected_error"),
    [
        (b"id,title\n1,run\n", "missing required columns ['status']"),
        (
            b"id,status,notes\n1,TODO,pending\n",
            "missing task label column 'task' or 'title'",
        ),
        (b"", "has no header"),
        (
            b"id,task,status,status\n1,run,TODO,TODO\n",
            "duplicate header columns ['status']",
        ),
        (b"\xff\n", "Cannot read taskmaster truth CSV"),
    ],
)
def test_taskmaster_truth_rejects_unreadable_header_before_revision_creation(
    tmp_path: Path,
    payload: bytes,
    expected_error: str,
) -> None:
    run_cli(tmp_path, "init")
    purpose, attempt = create_attempt(tmp_path)
    task_dir = tmp_path / ".codex-tasks" / "invalid_truth"
    task_dir.mkdir(parents=True)
    (task_dir / "TODO.csv").write_bytes(payload)
    schema_before = (tmp_path / "organize.schema").read_bytes()

    failed = subprocess.run(
        [
            sys.executable,
            str(CLI),
            "--root",
            str(tmp_path),
            "revision",
            "create",
            attempt,
            "invalid_truth",
            "--type",
            "trial",
            "--reason",
            "Reject invalid task truth",
            "--action",
            "Validate task truth",
            "--slot",
            "runs",
            "--task-dir",
            ".codex-tasks/invalid_truth",
            "--shape",
            "single",
        ],
        capture_output=True,
        text=True,
    )

    assert failed.returncode == 2
    assert expected_error in failed.stderr
    assert (tmp_path / "organize.schema").read_bytes() == schema_before
    assert not (tmp_path / "runs" / purpose / "01_baseline" / "01_invalid_truth").exists()
    assert not (tmp_path / "work" / purpose / "01_baseline" / "01_invalid_truth").exists()


@pytest.mark.parametrize(
    ("requested_shape", "detected_shape"),
    [
        ("single", "single-full"),
        ("single", "single"),
        ("batch", "batch"),
        ("epic", "epic"),
    ],
)
def test_taskmaster_init_shape_anchors_attach(
    tmp_path: Path,
    requested_shape: str,
    detected_shape: str,
) -> None:
    run_cli(tmp_path, "init")
    _, attempt = create_attempt(tmp_path)
    task_dir = tmp_path / ".codex-tasks" / "shape_anchor"
    task_dir.mkdir(parents=True)
    (task_dir / "links").mkdir()
    (task_dir / "PROGRESS.md").write_text("# Progress Log\n", encoding="utf-8")
    if detected_shape == "epic":
        (task_dir / "EPIC.md").write_text("# Epic\n", encoding="utf-8")
        (task_dir / "SUBTASKS.csv").write_text(
            "id,task,status\n1,child,TODO\n", encoding="utf-8"
        )
    else:
        (task_dir / "SPEC.md").write_text(
            "# Task Specification\n\n"
            f"- **Shape**: `{detected_shape}`\n",
            encoding="utf-8",
        )
        (task_dir / "TODO.csv").write_text(
            "id,task,status\n1,run,TODO\n", encoding="utf-8"
        )
        if detected_shape == "batch":
            batch_dir = task_dir / "batch"
            batch_dir.mkdir()
            (batch_dir / "BATCH.md").write_text("# Batch\n", encoding="utf-8")

    output = create_work(
        tmp_path,
        attempt,
        f"{requested_shape}_{detected_shape.replace('-', '_')}",
        "--slot",
        "analysis",
        "--task-dir",
        ".codex-tasks/shape_anchor",
        "--shape",
        requested_shape,
    )
    schema = json.loads((tmp_path / "organize.schema").read_text(encoding="utf-8"))
    attachment = schema["revisions"][output["revision"]]["taskmaster"]
    assert attachment["shape"] == requested_shape
    assert run_cli(tmp_path, "check", "--strict") == "OK"


@pytest.mark.parametrize(
    ("anchor", "requested_shape", "detected_shape"),
    [
        ("subtasks_only", "epic", "single-full"),
        ("todo_only", "batch", "single-full"),
        ("spec_single", "batch", "single-full"),
        ("epic", "single", "epic"),
    ],
)
def test_taskmaster_attachment_rejects_shape_anchor_mismatch(
    tmp_path: Path,
    anchor: str,
    requested_shape: str,
    detected_shape: str,
) -> None:
    run_cli(tmp_path, "init")
    purpose, attempt = create_attempt(tmp_path)
    task_dir = tmp_path / ".codex-tasks" / "shape_mismatch"
    task_dir.mkdir(parents=True)
    if anchor == "subtasks_only":
        (task_dir / "SUBTASKS.csv").write_text(
            "id,task,status\n1,child,TODO\n", encoding="utf-8"
        )
    elif anchor == "todo_only":
        (task_dir / "TODO.csv").write_text(
            "id,task,status\n1,run,TODO\n", encoding="utf-8"
        )
    elif anchor == "spec_single":
        (task_dir / "SPEC.md").write_text(
            "# Task Specification\n\n- **Shape**: `single-full`\n",
            encoding="utf-8",
        )
        (task_dir / "TODO.csv").write_text(
            "id,task,status\n1,run,TODO\n", encoding="utf-8"
        )
    else:
        (task_dir / "EPIC.md").write_text("# Epic\n", encoding="utf-8")
        (task_dir / "SUBTASKS.csv").write_text(
            "id,task,status\n1,child,TODO\n", encoding="utf-8"
        )
    schema_before = (tmp_path / "organize.schema").read_bytes()

    failed = subprocess.run(
        [
            sys.executable,
            str(CLI),
            "--root",
            str(tmp_path),
            "revision",
            "create",
            attempt,
            "shape_mismatch",
            "--type",
            "trial",
            "--reason",
            "Reject mismatched shape anchor",
            "--action",
            "Validate task shape",
            "--slot",
            "runs",
            "--task-dir",
            ".codex-tasks/shape_mismatch",
            "--shape",
            requested_shape,
        ],
        capture_output=True,
        text=True,
    )

    assert failed.returncode == 2
    assert f"Requested taskmaster shape {requested_shape!r}" in failed.stderr
    assert f"detected shape {detected_shape!r}" in failed.stderr
    assert (tmp_path / "organize.schema").read_bytes() == schema_before
    assert not (
        tmp_path / "runs" / purpose / "01_baseline" / "01_shape_mismatch"
    ).exists()
    assert not (
        tmp_path / "work" / purpose / "01_baseline" / "01_shape_mismatch"
    ).exists()


@pytest.mark.parametrize(
    ("shape", "provided_truth", "required_truth"),
    [
        ("single", "SUBTASKS.csv", "TODO.csv"),
        ("batch", "SUBTASKS.csv", "TODO.csv"),
        ("epic", "TODO.csv", "SUBTASKS.csv"),
    ],
)
def test_taskmaster_attachment_rejects_wrong_shape_truth(
    tmp_path: Path,
    shape: str,
    provided_truth: str,
    required_truth: str,
) -> None:
    run_cli(tmp_path, "init")
    purpose, attempt = create_attempt(tmp_path)
    task_dir = tmp_path / ".codex-tasks" / "wrong_shape"
    task_dir.mkdir(parents=True)
    if shape == "epic":
        (task_dir / "EPIC.md").write_text("# Epic\n", encoding="utf-8")
    else:
        declared_shape = "single-full" if shape == "single" else "batch"
        (task_dir / "SPEC.md").write_text(
            f"# Task Specification\n\n- **Shape**: `{declared_shape}`\n",
            encoding="utf-8",
        )
    (task_dir / provided_truth).write_text(
        "id,title,status\n1,run,TODO\n", encoding="utf-8"
    )
    schema_before = (tmp_path / "organize.schema").read_bytes()

    failed = subprocess.run(
        [
            sys.executable,
            str(CLI),
            "--root",
            str(tmp_path),
            "revision",
            "create",
            attempt,
            "wrong_shape",
            "--type",
            "trial",
            "--reason",
            "Reject wrong task shape",
            "--action",
            "Validate active truth",
            "--slot",
            "runs",
            "--task-dir",
            ".codex-tasks/wrong_shape",
            "--shape",
            shape,
        ],
        capture_output=True,
        text=True,
    )

    assert failed.returncode == 2
    assert f"requires active truth {required_truth}" in failed.stderr
    assert (tmp_path / "organize.schema").read_bytes() == schema_before
    assert not (tmp_path / "runs" / purpose / "01_baseline" / "01_wrong_shape").exists()
    assert not (tmp_path / "work" / purpose / "01_baseline" / "01_wrong_shape").exists()


def test_taskmaster_active_truth_symlink_cannot_break_or_escape(tmp_path: Path) -> None:
    run_cli(tmp_path, "init")
    purpose, attempt = create_attempt(tmp_path)
    task_dir = tmp_path / ".codex-tasks" / "symlink_truth"
    task_dir.mkdir(parents=True)
    active_truth = task_dir / "TODO.csv"
    outside_truth = tmp_path / "data" / "outside.csv"
    outside_truth.parent.mkdir(parents=True)
    outside_truth.write_text("id,title,status\n1,run,TODO\n", encoding="utf-8")
    schema_before = (tmp_path / "organize.schema").read_bytes()
    command = [
        sys.executable,
        str(CLI),
        "--root",
        str(tmp_path),
        "revision",
        "create",
        attempt,
        "symlink_truth",
        "--type",
        "trial",
        "--reason",
        "Reject escaped task truth",
        "--action",
        "Validate truth containment",
        "--slot",
        "runs",
        "--task-dir",
        ".codex-tasks/symlink_truth",
        "--shape",
        "single",
    ]

    for target, expected_error in (
        (task_dir / "missing.csv", "Cannot resolve taskmaster active truth"),
        (outside_truth, "escapes taskmaster task directory"),
    ):
        active_truth.symlink_to(target)
        failed = subprocess.run(command, capture_output=True, text=True)
        assert failed.returncode == 2
        assert expected_error in failed.stderr
        assert (tmp_path / "organize.schema").read_bytes() == schema_before
        assert not (
            tmp_path / "runs" / purpose / "01_baseline" / "01_symlink_truth"
        ).exists()
        assert not (
            tmp_path / "work" / purpose / "01_baseline" / "01_symlink_truth"
        ).exists()
        active_truth.unlink()


def test_epic_attachment_accepts_real_title_schema(tmp_path: Path) -> None:
    run_cli(tmp_path, "init")
    _, attempt = create_attempt(tmp_path)
    task_dir = tmp_path / ".codex-tasks" / "epic"
    task_dir.mkdir(parents=True)
    (task_dir / "EPIC.md").write_text("# Epic\n\n## Goal\nShip work\n", encoding="utf-8")
    truth_dir = task_dir / "truth"
    truth_dir.mkdir()
    (truth_dir / "subtasks.csv").write_text(
        "id,title,task_type,status,depends_on,task_dir,acceptance_criteria,"
        "validation_command,completed_at,retry_count,notes\n"
        "1,Implement API,single-full,TODO,,tasks/api,API tests pass,pytest,,,\n",
        encoding="utf-8",
    )
    (task_dir / "SUBTASKS.csv").symlink_to("truth/subtasks.csv")
    (task_dir / "STORY.md").write_text("# Derived story\n", encoding="utf-8")

    output = create_work(
        tmp_path,
        attempt,
        "epic_attached",
        "--slot",
        "analysis",
        "--task-dir",
        ".codex-tasks/epic",
        "--shape",
        "epic",
    )
    schema = json.loads((tmp_path / "organize.schema").read_text(encoding="utf-8"))
    attachment = schema["revisions"][output["revision"]]["taskmaster"]
    assert attachment["shape"] == "epic"
    assert attachment["truth_files"] == ["EPIC.md", "SUBTASKS.csv"]
    assert run_cli(tmp_path, "check", "--strict") == "OK"


def test_action_reason_and_explicit_result_sync_to_schema_and_manifest(tmp_path: Path) -> None:
    run_cli(tmp_path, "init")
    _, attempt = create_attempt(tmp_path)
    output = create_work(tmp_path, attempt, "measured", "--slot", "analysis")
    revision = output["revision"]

    schema = json.loads((tmp_path / "organize.schema").read_text(encoding="utf-8"))
    record = schema["revisions"][revision]
    manifest = json.loads(
        Path(output["manifest_path"]["absolute_path"]).read_text(encoding="utf-8")
    )
    assert record["reason"] == "Why measured"
    assert record["action"] == "Run measured"
    assert record["result"] is None
    assert manifest["revision"]["reason"] == "Why measured"
    assert manifest["revision"]["action"] == "Run measured"
    assert manifest["revision"]["result"] is None

    run_cli(
        tmp_path,
        "status",
        revision,
        "--status",
        "accepted",
        "--reason",
        "Validated output",
        "--result",
        "The benchmark improved by 12%",
    )
    schema = json.loads((tmp_path / "organize.schema").read_text(encoding="utf-8"))
    record = schema["revisions"][revision]
    manifest = json.loads(
        Path(output["manifest_path"]["absolute_path"]).read_text(encoding="utf-8")
    )
    assert record["status"] == "accepted"
    assert record["result"] == "The benchmark improved by 12%"
    assert record["status_history"][-1]["result"] == "The benchmark improved by 12%"
    assert manifest["revision"]["status"] == "accepted"
    assert manifest["revision"]["result"] == "The benchmark improved by 12%"


@pytest.mark.parametrize("compact", [False, True])
def test_markdown_export_renders_stable_complete_story(tmp_path: Path, compact: bool) -> None:
    run_cli(tmp_path, "init")
    if compact:
        compact_operations(tmp_path)
    _, attempt = create_attempt(tmp_path)
    task_dir = tmp_path / ".codex-tasks" / "story"
    task_dir.mkdir(parents=True)
    (task_dir / "TODO.csv").write_text(
        "id,title,status\n1,run,TODO\n", encoding="utf-8"
    )
    completed = create_work(
        tmp_path,
        attempt,
        "completed",
        "--slot",
        "runs",
        "--slot",
        "logs",
        "--task-dir",
        ".codex-tasks/story",
        "--shape",
        "single",
    )
    run_cli(
        tmp_path,
        "status",
        completed["revision"],
        "--status",
        "accepted",
        "--reason",
        "Review passed",
        "--result",
        "Produced a validated benchmark",
    )
    pending = create_work(tmp_path, attempt, "pending", "--slot", "analysis")

    story = run_cli(tmp_path, "export", "markdown")
    assert "# File-organize Work Story" in story
    assert "## Timeline" in story
    assert "Goal created: **Benchmark goal** (`001_benchmark`)" in story
    assert f"Work created: `{completed['revision']}`" in story
    assert f"Taskmaster attached to Work `{completed['revision']}`" in story
    assert f"Work status: `{completed['revision']}` -> `accepted`" in story
    assert "  - Reason: Review passed" in story
    assert "  - Result: Produced a validated benchmark" in story
    assert f"Work created: `{pending['revision']}`" in story
    assert "## Goal: Benchmark goal (`001_benchmark`)" in story
    assert "- Hypothesis: A focused baseline will answer the question" in story
    assert f"#### Work: `{completed['revision']}`" in story
    assert "- Why: Why completed" in story
    assert "- Action: Run completed" in story
    assert "- Result: Produced a validated benchmark" in story
    assert "  - `runs`: `runs/001_benchmark/01_baseline/01_completed`" in story
    assert "  - `logs`: `logs/001_benchmark/01_baseline/01_completed`" in story
    assert "- Taskmaster: `.codex-tasks/story` (shape: `single`; truth: `TODO.csv`)" in story
    assert f"#### Work: `{pending['revision']}`" in story
    assert "- Action: Run pending" in story
    assert "- Result: _Not recorded yet._" in story
    assert "  - `analysis`: `analysis/001_benchmark/01_baseline/02_pending`" in story
    assert story.index(completed["revision"]) < story.index(pending["revision"])
    assert story.index(f"Work created: `{completed['revision']}`") < story.index(
        f"Work status: `{completed['revision']}` -> `accepted`"
    )
    assert story.index(
        f"Work status: `{completed['revision']}` -> `accepted`"
    ) < story.index(f"Work created: `{pending['revision']}`")


@pytest.mark.parametrize("compact", [False, True])
def test_markdown_timeline_preserves_strategy_lineage_and_adoption(
    tmp_path: Path, compact: bool
) -> None:
    run_cli(tmp_path, "init")
    if compact:
        compact_operations(tmp_path)
    purpose = run_cli(
        tmp_path,
        "purpose",
        "create",
        "redesign",
        "--title",
        "Redesign failed geometry",
    )
    first_attempt = run_cli(
        tmp_path,
        "attempt",
        "create",
        purpose,
        "constraints",
        "--hypothesis",
        "Constraints will preserve geometry",
    )
    failed = create_work(tmp_path, first_attempt, "initial", "--slot", "runs")
    run_cli(
        tmp_path,
        "status",
        failed["revision"],
        "--status",
        "failed",
        "--reason",
        "Geometry drifted after relaxation",
        "--result",
        "Bond RMSD reached 2.4 A",
    )
    run_cli(
        tmp_path,
        "status",
        first_attempt,
        "--status",
        "abandoned",
        "--reason",
        "Constraint strategy could not preserve the bond",
    )
    second_attempt = run_cli(
        tmp_path,
        "attempt",
        "create",
        purpose,
        "bonded",
        "--hypothesis",
        "Explicit bonded topology will preserve geometry",
    )
    rescued = create_work(
        tmp_path,
        second_attempt,
        "bonded_fix",
        "--slot",
        "analysis",
        "--parent",
        failed["revision"],
    )
    legacy = tmp_path / "data" / "legacy_result"
    legacy.mkdir(parents=True)
    (legacy / "metrics.tsv").write_text("metric\tvalue\nrmsd\t0.4\n", encoding="utf-8")
    run_cli(
        tmp_path,
        "adopt",
        "data/legacy_result",
        "--as",
        rescued["revision"],
        "--slot",
        "analysis",
        "--mode",
        "link",
        "--name",
        "legacy_result",
        "--reason",
        "Reuse the validated comparison metrics",
    )

    story = run_cli(tmp_path, "export", "markdown")
    failed_create = f"Work created: `{failed['revision']}`"
    failed_status = f"Work status: `{failed['revision']}` -> `failed`"
    abandoned_status = f"Attempt status: `{first_attempt}` -> `abandoned`"
    second_create = f"Attempt created: `{second_attempt}`"
    rescued_create = f"Work created: `{rescued['revision']}`"
    adopted = f"Artifact adopted into Work `{rescued['revision']}`"
    for text in (
        failed_create,
        failed_status,
        abandoned_status,
        second_create,
        rescued_create,
        adopted,
        "  - Result: Bond RMSD reached 2.4 A",
        f"  - Parents: `{failed['revision']}`",
        "  - Why: Reuse the validated comparison metrics",
    ):
        assert text in story
    positions = [
        story.index(text)
        for text in (
            failed_create,
            failed_status,
            abandoned_status,
            second_create,
            rescued_create,
            adopted,
        )
    ]
    assert positions == sorted(positions)

    schema = json.loads((tmp_path / "organize.schema").read_text(encoding="utf-8"))
    operations = read_sidecar(tmp_path) if compact else schema["operations"]
    purpose_operation = next(op for op in operations if op["operation"] == "purpose_create")
    attempt_operation = next(op for op in operations if op["operation"] == "attempt_create")
    rescued_operation = next(
        op
        for op in operations
        if op["operation"] == "revision_create" and op["revision"] == rescued["revision"]
    )
    assert purpose_operation["title"] == "Redesign failed geometry"
    assert attempt_operation["hypothesis"] == "Constraints will preserve geometry"
    assert rescued_operation["reason"] == "Why bonded_fix"
    assert rescued_operation["parents"] == [failed["revision"]]


@pytest.mark.parametrize("compact", [False, True])
def test_legacy_v2_without_action_or_result_still_checks_and_exports(
    tmp_path: Path, compact: bool
) -> None:
    run_cli(tmp_path, "init")
    _, attempt = create_attempt(tmp_path)
    output = create_work(tmp_path, attempt, "legacy", "--slot", "runs")
    if compact:
        compact_operations(tmp_path)

    schema_path = tmp_path / "organize.schema"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    record = schema["revisions"][output["revision"]]
    record.pop("action")
    record.pop("result")
    schema["agents_notice"] = fileorg.LEGACY_AGENTS_NOTICE
    schema_path.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    agents_path = tmp_path / "AGENTS.md"
    agents_path.write_text(
        agents_path.read_text(encoding="utf-8").replace(
            fileorg.AGENTS_NOTICE,
            fileorg.LEGACY_AGENTS_NOTICE,
        ),
        encoding="utf-8",
    )
    manifest_path = Path(output["manifest_path"]["absolute_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["revision"].pop("action")
    manifest["revision"].pop("result")
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    assert run_cli(tmp_path, "check", "--strict") == "OK"
    story = run_cli(tmp_path, "export", "markdown")
    assert story.count("_Not recorded (legacy schema v2 record)._") == 2


def test_narrative_cli_fields_reject_cr_lf_without_mutation(tmp_path: Path) -> None:
    run_cli(tmp_path, "init")

    def assert_rejected(*args: str) -> None:
        schema_before = (tmp_path / "organize.schema").read_bytes()
        result = subprocess.run(
            [sys.executable, str(CLI), "--root", str(tmp_path), *args],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 2
        assert "CR/LF are not allowed" in result.stderr
        assert "Traceback" not in result.stderr
        assert (tmp_path / "organize.schema").read_bytes() == schema_before

    assert_rejected("purpose", "create", "bad_title", "--title", "first\nsecond")
    assert_rejected(
        "purpose",
        "create",
        "bad_description",
        "--title",
        "Valid",
        "--description",
        "first\rsecond",
    )
    purpose = run_cli(tmp_path, "purpose", "create", "safe", "--title", "Safe")
    assert_rejected(
        "attempt",
        "create",
        purpose,
        "bad_hypothesis",
        "--hypothesis",
        "first\nsecond",
    )
    attempt = run_cli(
        tmp_path,
        "attempt",
        "create",
        purpose,
        "safe",
        "--hypothesis",
        "Safe hypothesis",
    )
    assert_rejected(
        "revision",
        "create",
        attempt,
        "bad_reason",
        "--type",
        "trial",
        "--reason",
        "first\nsecond",
    )
    assert_rejected(
        "revision",
        "create",
        attempt,
        "bad_action",
        "--type",
        "trial",
        "--reason",
        "Safe reason",
        "--action",
        "first\rsecond",
    )
    output = create_work(tmp_path, attempt, "safe", "--slot", "analysis")
    revision = output["revision"]
    assert_rejected(
        "status",
        revision,
        "--status",
        "running",
        "--reason",
        "first\nsecond",
    )
    assert_rejected(
        "status",
        revision,
        "--status",
        "accepted",
        "--reason",
        "Safe reason",
        "--result",
        "first\rsecond",
    )
    source = tmp_path / "data" / "legacy"
    source.mkdir(parents=True)
    assert_rejected(
        "adopt",
        "data/legacy",
        "--as",
        revision,
        "--slot",
        "analysis",
        "--reason",
        "first\nsecond",
    )


@pytest.mark.parametrize(
    ("record", "message"),
    [
        (
            {"id": "op-000001", "timestamp": [], "operation": "future_event"},
            "operation timestamp must be a string",
        ),
        (
            {"id": "op-000001", "timestamp": "now", "operation": {}},
            "operation name must be a string",
        ),
        (
            {
                "id": "op-000001",
                "timestamp": "now",
                "operation": "purpose_create",
                "title": {"html": "<script>"},
            },
            "purpose_create.title must be a string",
        ),
        (
            {
                "id": "op-000001",
                "timestamp": "now",
                "operation": "revision_create",
                "parents": [{"html": "<script>"}],
            },
            "revision_create.parents must be an array of strings",
        ),
    ],
)
def test_operation_validation_rejects_malicious_field_types(
    record: dict, message: str
) -> None:
    with pytest.raises(fileorg.FileorgError, match=message) as error:
        fileorg.validate_operation_records([record], "fixture")
    assert "<script>" not in str(error.value)


def test_unknown_operation_is_preserved_but_safely_ignored(tmp_path: Path) -> None:
    run_cli(tmp_path, "init")
    run_cli(tmp_path, "purpose", "create", "safe", "--title", "Safe goal")
    schema_path = tmp_path / "organize.schema"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    unknown = {
        "id": f"op-{len(schema['operations']) + 1:06d}",
        "timestamp": "2026-07-22T00:00:00+00:00",
        "operation": "future_event",
        "payload": [{"html": "<script>UNKNOWN_HTML</script>", "token": "UNKNOWN_SECRET"}],
    }
    schema["operations"].append(unknown)
    schema_path.write_text(
        json.dumps(schema, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    story = run_cli(tmp_path, "export", "markdown")
    assert "UNKNOWN_HTML" not in story
    assert "UNKNOWN_SECRET" not in story
    assert json.loads(schema_path.read_text(encoding="utf-8"))["operations"][-1] == unknown


def test_markdown_export_escapes_legacy_values_and_redacts_secrets(
    tmp_path: Path,
) -> None:
    run_cli(tmp_path, "init")
    purpose = run_cli(tmp_path, "purpose", "create", "legacy", "--title", "Safe goal")
    attempt = run_cli(
        tmp_path,
        "attempt",
        "create",
        purpose,
        "legacy",
        "--hypothesis",
        "Safe hypothesis",
    )
    output = create_work(tmp_path, attempt, "legacy", "--slot", "runs")

    schema_path = tmp_path / "organize.schema"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    for operation in schema["operations"]:
        if operation["operation"] == "purpose_create":
            operation.pop("title")
            operation.pop("description")
        elif operation["operation"] == "attempt_create":
            operation.pop("hypothesis")
        elif operation["operation"] == "revision_create":
            operation.pop("reason")
            operation.pop("action")

    purpose_record = schema["purposes"][purpose]
    purpose_record["title"] = "Goal\n## forged <script>HTML_PAYLOAD</script> **bold**"
    purpose_record["description"] = (
        "Bearer BEARVALUE token=TOKVALUE api_key=KEYVALUE "
        "password=PASSVALUE secret=SECRETVALUE"
    )
    schema["attempts"][attempt]["hypothesis"] = ["<script>LIST_PAYLOAD</script>"]
    revision = schema["revisions"][output["revision"]]
    revision["reason"] = "Why [link](javascript:alert(1))"
    revision["action"] = "Run `unsafe`\r\n## forged action"
    revision["result"] = {"html": "<script>DICT_PAYLOAD</script>"}
    revision["slots"]["runs"] = "runs/value` <script>CODE_PAYLOAD</script> --token CODESECRET"
    schema_path.write_text(
        json.dumps(schema, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    story = run_cli(tmp_path, "export", "markdown")
    for secret in (
        "BEARVALUE",
        "TOKVALUE",
        "KEYVALUE",
        "PASSVALUE",
        "SECRETVALUE",
        "CODESECRET",
    ):
        assert secret not in story
    for payload in ("LIST_PAYLOAD", "DICT_PAYLOAD"):
        assert payload not in story
    assert "<script>" not in story
    assert "\n## forged" not in story
    assert r"&lt;script&gt;HTML\_PAYLOAD&lt;/script&gt;" in story
    assert r"&lt;script&gt;CODE_PAYLOAD&lt;/script&gt;" in story
    assert r"\*\*bold\*\*" in story
    assert r"Why \[link\](javascript:alert(1))" in story
    assert "[REDACTED]" in story
    assert "_Invalid non-scalar value._" in story
    assert "``" in story
