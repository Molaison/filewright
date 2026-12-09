"""A small, self-checking research handoff. Requires only Python 3.9+ on Unix."""
from pathlib import Path
from subprocess import run
from sys import executable
from tempfile import TemporaryDirectory

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "fileorg.py"

with TemporaryDirectory(prefix="filewright-demo-") as workspace:
    root = Path(workspace)

    def fileorg(*args):
        result = run([executable, str(SCRIPT), *args], cwd=root, check=True,
                     stdout=-1, text=True)
        return result.stdout.strip()

    fileorg("init")
    goal = fileorg("purpose", "create", "calibration", "--title", "Compare readings")
    first = fileorg("attempt", "create", goal, "control",
                    "--hypothesis", "Reference drift explains the offset")
    second = fileorg("attempt", "create", goal, "alternative",
                     "--hypothesis", "A loose connector explains the offset")
    rev_a = fileorg("revision", "create", first, "paired", "--slot", "runs")
    rev_b = fileorg("revision", "create", second, "paired", "--slot", "runs")

    for rev, values in ((rev_a, "20.1,20.0"), (rev_b, "21.4,20.0")):
        (root / "work" / rev / "runs" / "readings.csv").write_text(
            "sensor,reference\n" + values + "\n", encoding="utf-8")

    found = [line.split("\t")[0] for line in fileorg("query", "drift").splitlines()]
    expected = "sensor,reference\n20.1,20.0\n"
    if found != [rev_a] or (root / "runs" / rev_a / "readings.csv").read_text() != expected:
        raise SystemExit("FAIL: the handoff did not recover exactly the drift experiment")
    if (root / "runs" / rev_b / "readings.csv").read_text() == expected:
        raise SystemExit("FAIL: the two experiment outputs were mixed")
    print("Recovered:", rev_a)
    print("Data row:", expected.splitlines()[1])
    print("Path check:", fileorg("check", "--strict"))
