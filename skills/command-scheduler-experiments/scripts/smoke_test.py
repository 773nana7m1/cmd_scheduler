#!/usr/bin/env python3
"""Exercise generated runners with tiny mock solvers, never real experiments."""

from __future__ import annotations

import argparse
import csv
import ctypes
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path


MOCK = r'''#!/usr/bin/env python3
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

if Path(sys.argv[1]).name.startswith("slow"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child_code = "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(20)"
    child = subprocess.Popen([sys.executable, "-c", child_code],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.08)
    Path("ready.json").write_text(json.dumps([os.getpid(), child.pid]))
    print("solver-running", flush=True)
    time.sleep(20)
else:
    Path("report.json").write_text(json.dumps(
        {"solver_status": "MOCK_DONE", "objective": 42, "mock_metric": 7.5}))
    if "--proof" in sys.argv:
        Path(sys.argv[sys.argv.index("--proof") + 1]).write_text("mock-proof\n")
    print(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(),
                      "omp_threads": os.environ.get("OMP_NUM_THREADS")}, ensure_ascii=False))
    print("mock-stderr", file=sys.stderr)
    sys.exit(10)
'''


def wait_until(predicate, seconds=6):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("timed out waiting for test condition")


def is_running(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return False
    return state not in {"Z", "X"}


def reap_adopted_children():
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return


def assert_clean(output: Path):
    for ready in output.glob("artifacts/*/ready.json"):
        for pid in json.loads(ready.read_text()):
            assert not is_running(pid), f"solver descendant still running: {pid}"
    reap_adopted_children()


def run(command, expected=0):
    result = subprocess.run(command, text=True, capture_output=True, timeout=10)
    assert result.returncode == expected, (result.returncode, result.stdout, result.stderr)
    return result


def read_rows(output: Path):
    with (output / "results.csv").open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def single_output(parent: Path) -> Path:
    children = [path for path in parent.iterdir() if path.is_dir()]
    assert len(children) == 1, children
    return children[0]


def check(root: Path, scheduler_root: Path):
    skill = Path(__file__).resolve().parents[1]
    runner = root / "generated runner.py"
    generator = [sys.executable, str(skill / "scripts" / "create_experiment.py"),
                 "--output", str(runner), "--name", "mock-regression",
                 "--scheduler-root", str(scheduler_root)]
    run(generator)
    original = runner.read_bytes()
    run(generator, expected=2)
    assert runner.read_bytes() == original
    solver = root / "mock solver.py"
    solver.write_text(MOCK, encoding="utf-8")
    solver.chmod(0o755)
    data = root / "data with spaces"
    for relative in ("a/same.wcnf", "b/same.wcnf", "c other.wcnf", "中文.wcnf", "skip.txt"):
        path = data / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("mock-instance\n", encoding="utf-8")

    def command(input_path, output, cutoff="5", jobs="4"):
        return [sys.executable, str(runner), "--solver", str(solver),
                "--instances", str(input_path), "--output", str(output),
                "--timeout", cutoff, "--jobs", jobs, "--numa-policy", "none",
                "--terminate-grace", "0.2"]

    marker = root / "must-not-be-created"
    extra = f'--config "/path with spaces/config" --literal "$(touch {marker})" --label ";" --text 中文'
    extra += ' --proof "{task_dir}/proof file.pbp"'
    output_parent = root / "normal"
    base = command(data, output_parent) + ["--pattern", "*.wcnf", "--pattern", "*.wcnf", "--recursive"]
    preview = json.loads(run(base + ["--dry-run", "--", extra]).stdout)
    assert len(preview["tasks"]) == 4
    assert not output_parent.exists()
    assert Path(preview["run"]["output_dir"]).parent == output_parent
    assert Path(preview["run"]["output_dir"]).name.endswith("_mock-regression")
    assert not marker.exists()
    run(base + ["--", extra])
    output = single_output(output_parent)
    assert output.name[:8].isdigit() and output.name.endswith("_mock-regression")
    records = [json.loads(line) for line in (output / "results.jsonl").read_text().splitlines()]
    assert len(records) == len({row["task_id"] for row in records}) == 4
    for row in records:
        assert row["state"] == "EXITED" and row["returncode"] == 10
        assert row["solver_status"] == "UNPARSED"
        captured = json.loads(Path(row["stdout_file"]).read_text())
        expected_extra = [token.replace("{task_dir}", row["cwd"]) for token in shlex.split(extra)]
        assert captured["argv"] == [row["instance"], *expected_extra]
        assert captured["cwd"] == row["cwd"] and captured["omp_threads"] == "1"
        assert Path(row["stderr_file"]).read_text().strip() == "mock-stderr"
        assert (Path(row["cwd"]) / "proof file.pbp").read_text().strip() == "mock-proof"
        assert Path(row["stdout_file"]).parent == output / "log" / row["task_id"]
        assert Path(row["cwd"]) == output / "artifacts" / row["task_id"]
    assert len(read_rows(output)) == 4 and not marker.exists()
    assert json.loads((output / "run.json").read_text())["unfinished"] == 0
    original_csv = (output / "results.csv").read_bytes()
    run(base)  # The same parent accepts another isolated timestamp-prefixed run.
    assert len(list(output_parent.iterdir())) == 2
    assert (output / "results.csv").read_bytes() == original_csv
    print("PASS timestamp directories, log/ layout, quoting, task output files, and four-task parallel run")

    flexible_solver = root / "flexible solver.py"
    flexible_solver.write_text('''#!/usr/bin/env python3
import json,sys
from pathlib import Path
args = sys.argv[1:]
assert args[:4] == ["seed=7", "-single-dash", "--long-option=yes", "value with space"]
assert args[-4] == "-i" and args[-2] == "-o"
Path(args[-1]).write_text(Path(args[-3]).read_text())
print(json.dumps(args))
''', encoding="utf-8")
    flexible_solver.chmod(0o755)
    output_parent = root / "flexible"
    flexible = command(data, output_parent) + ["--pattern", "*.wcnf", "--recursive",
        "--run-name", "flexible-setting", "--command-template",
        '{solver} {extra_args} -i {instance} -o "{task_dir}/output file.sol"',
        "--", 'seed=7 -single-dash --long-option=yes "value with space"']
    flexible[flexible.index("--solver") + 1] = str(flexible_solver)
    run(flexible)
    output = single_output(output_parent)
    assert output.name.endswith("_flexible-setting")
    for row in read_rows(output):
        assert row["returncode"] == "0"
        assert (Path(row["stdout_file"]).parent / "result.json").is_file()
        assert (output / "artifacts" / row["task_id"] / "output file.sol").is_file()
    print("PASS custom command order, single/double dashes, key=value, and per-task solution paths")

    custom_runner = root / "custom-summary.py"
    custom_runner.write_text(runner.read_text().replace(
        "CSV_COLUMNS = [", 'CSV_COLUMNS = ["mock_metric",', 1).replace(
        'return {"solver_status": "UNPARSED", "objective": None}',
        'return json.loads((task_dir / "report.json").read_text())', 1),
        encoding="utf-8")
    output_parent = root / "custom-summary"
    custom = command(data, output_parent) + ["--pattern", "*.wcnf", "--recursive"]
    custom[1] = str(custom_runner)
    run(custom)
    output = single_output(output_parent)
    for row in read_rows(output):
        assert next(iter(row)) == "mock_metric" and row["mock_metric"] == "7.5"
        assert row["solver_status"] == "MOCK_DONE" and row["objective"] == "42"
    print("PASS custom summary columns and parsing a solver-generated report file")

    slow = root / "slow.wcnf"
    slow.write_text("mock\n")
    output_parent = root / "timeout"
    run(command(slow, output_parent, cutoff="0.5"))
    output = single_output(output_parent)
    row = read_rows(output)[0]
    assert row["state"] == "TIMEOUT" and "SIGKILL" in row["detail"]
    assert_clean(output)
    print("PASS hard timeout kills a solver and a TERM-ignoring child with redirected streams")

    mixed = root / "mixed"
    mixed.mkdir()
    for name in ("fast.wcnf", "slow-a.wcnf", "slow-b.wcnf", "slow-c.wcnf", "slow-d.wcnf"):
        (mixed / name).write_text("mock\n")
    for stop_signal in (signal.SIGINT, signal.SIGTERM):
        output_parent = root / f"signal-{int(stop_signal)}"
        process = subprocess.Popen(command(mixed, output_parent), text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            wait_until(lambda: output_parent.is_dir() and len(list(output_parent.iterdir())) == 1)
            output = single_output(output_parent)
            wait_until(lambda: (output / "results.csv").exists() and
                       len(read_rows(output)) >= 1 and
                       len(list(output.glob("artifacts/*/ready.json"))) >= 3)
            process.send_signal(stop_signal)
            time.sleep(0.04)
            if process.poll() is None:
                process.send_signal(stop_signal)
            stdout, stderr = process.communicate(timeout=6)
            assert process.returncode == 128 + stop_signal, (stdout, stderr)
            manifest = json.loads((output / "run.json").read_text())
            assert manifest["status"] == "interrupted" and manifest["completed"] == 1
            assert manifest["unfinished"] == 4 and len(read_rows(output)) == 1
            assert_clean(output)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
        print(f"PASS {stop_signal.name}, repeated stop, child cleanup, and completed-result checkpoint")

    # A real callback failure must stop the other active solver, not keep dispatching.
    failing = root / "failing-runner.py"
    failing.write_text(runner.read_text().replace(
        'return {"solver_status": "UNPARSED", "objective": None}',
        'raise RuntimeError("mock parser failure")', 1), encoding="utf-8")
    output_parent = root / "callback-failure"
    cmd = command(mixed, output_parent)
    cmd[1] = str(failing)
    run(cmd, expected=1)
    output = single_output(output_parent)
    assert json.loads((output / "run.json").read_text())["status"] == "failed"
    assert_clean(output)
    print("PASS callback failure cleanup")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scheduler-root", type=Path,
                        default=Path("/home/caiyujie/Maxsat/command_scheduler"))
    args = parser.parse_args()
    # Adopt/reap the intentionally orphaned mock grandchildren on Linux.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER, process-local only
        raise OSError(ctypes.get_errno(), "cannot enable test child reaping")
    with tempfile.TemporaryDirectory(prefix="command-scheduler-skill-") as directory:
        check(Path(directory), args.scheduler_root.resolve())
    reap_adopted_children()


if __name__ == "__main__":
    main()
