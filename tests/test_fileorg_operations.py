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
        "--action",
        "Run benchmark",
        "--slot",
        "runs",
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
    assert story.count("_Not recorded (legacy schema v2 record)._") == 2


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
    (task_dir / "TODO.csv").write_text("id,title\n1,run\n", encoding="utf-8")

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
    (task_dir / "TODO.csv").write_text("id,title\n1,run\n", encoding="utf-8")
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
