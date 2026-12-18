#!/usr/bin/env python3
"""Batch solver experiments through the local command_scheduler package."""

from __future__ import annotations

import argparse
import csv
import hashlib
import importlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


EXPERIMENT_NAME = "generic"
DEFAULT_SCHEDULER_ROOT = "/home/caiyujie/Maxsat/command_scheduler"
DEFAULT_COMMAND_TEMPLATE = "{solver} {instance} {extra_args}"
CSV_COLUMNS = [
    "task_id", "instance", "state", "returncode", "solver_status", "objective",
    "wall_sec", "cpu", "numa_node", "detail", "stdout_file", "stderr_file",
]


def build_solver_argv(solver: Path, instance: Path, extra_args: list[str],
                      context: dict[str, str], command_template: str) -> list[str]:
    """Preserve option spelling and expand task paths after tokenization."""
    values = {**context, "solver": str(solver), "instance": str(instance)}
    tokens = shlex.split(command_template)
    if tokens.count("{extra_args}") != 1:
        raise ValueError("command template must contain one standalone {extra_args} token")
    marker = re.compile(r"\{(" + "|".join(re.escape(key) for key in values) + r")\}")

    def expand(token):
        # A single substitution pass preserves braces inside inserted paths.
        return marker.sub(lambda match: values[match.group(1)], token)

    expanded_extra = [expand(token) for token in extra_args]
    argv = []
    for token in tokens:
        if token == "{extra_args}":
            argv.extend(expanded_extra)
        else:
            argv.append(expand(token))
    return argv


def build_output_dir(output_root: Path, run_name: str) -> Path:
    """Default layout; adapt naming/timezone here when a project requests it."""
    label = re.sub(r"[^\w.-]+", "-", run_name).strip("._-") or "experiment"
    stamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")
    return output_root / f"{stamp}_{label}"


def parse_solver_result(stdout: str, stderr: str, returncode: int | None,
                        task_dir: Path) -> dict:
    """Parse documented streams/codes or solver-generated files in task_dir."""
    return {"solver_status": "UNPARSED", "objective": None}


def build_summary_row(result, parsed: dict, stdout_file: Path, stderr_file: Path) -> dict:
    """Adapt this function and CSV_COLUMNS for requested columns and units."""
    record = {
        "task_id": result.task.task_id, "instance": result.task.metadata["instance"],
        "state": str(result.state), "returncode": result.returncode,
        "solver_status": parsed.get("solver_status", "UNPARSED"),
        "objective": parsed.get("objective"), "wall_sec": result.wall_sec,
        "cpu": result.cpu, "numa_node": result.numa_node, "detail": result.detail,
        "stdout_file": str(stdout_file), "stderr_file": str(stderr_file),
    }
    for column in CSV_COLUMNS:
        if column not in record:
            record[column] = parsed.get(column)
    return record


class StopExperiment(BaseException):
    def __init__(self, signum: int):
        self.signum = signum
        super().__init__(f"received signal {signum}")


@contextmanager
def stop_signals():
    signals = (signal.SIGINT, signal.SIGTERM)
    previous = {sig: signal.getsignal(sig) for sig in signals}

    def handle(signum, _frame):
        # A repeated Ctrl-C must not interrupt the scheduler's TERM/KILL + join.
        for sig in signals:
            signal.signal(sig, signal.SIG_IGN)
        raise StopExperiment(signum)

    try:
        for sig in signals:
            signal.signal(sig, handle)
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def finite_seconds(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be finite and positive")
    return number


def parse_args():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Put all harness options first. End with -- '--solver-option value'.",
    )
    parser.add_argument("--solver", type=Path, required=True)
    parser.add_argument("--instances", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True,
                        help="parent directory for a new timestamp-prefixed run directory")
    parser.add_argument("--run-name", default=EXPERIMENT_NAME,
                        help="label after the timestamp; defaults to the generated experiment name")
    parser.add_argument("--command-template", default=DEFAULT_COMMAND_TEMPLATE,
                        help="quoted argv template with one standalone {extra_args} token")
    parser.add_argument("--timeout", type=finite_seconds, required=True,
                        help="external hard wall limit in seconds per instance")
    parser.add_argument("--jobs", type=positive_int, default=4)
    parser.add_argument("--pattern", action="append", help="repeatable directory glob")
    parser.add_argument("--recursive", action="store_true")
    parser.add_argument("--limit", type=positive_int, help="first N sorted instances")
    parser.add_argument("--numa-policy", choices=("auto", "local", "none"), default="auto")
    parser.add_argument("--terminate-grace", type=finite_seconds, default=1.0)
    parser.add_argument("--scheduler-root", type=Path, default=Path(DEFAULT_SCHEDULER_ROOT))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("extra_args", nargs="?", default="",
                        help="one quoted string of solver arguments, after --")
    args = parser.parse_args()
    try:
        args.solver_args = shlex.split(args.extra_args)
    except ValueError as error:
        parser.error(f"invalid solver arguments: {error}")
    return args


def load_scheduler(root: Path):
    root = root.expanduser().resolve()
    if not (root / "scheduler.py").is_file() or not (root / "__init__.py").is_file():
        raise ValueError(f"--scheduler-root must point to the command_scheduler package: {root}")
    sys.path.insert(0, str(root.parent))
    module = importlib.import_module(root.name)
    if Path(module.__file__).resolve() != root / "__init__.py":
        raise ValueError(f"imported a different scheduler package: {module.__file__}")
    return module, root


def discover_instances(args) -> list[Path]:
    source = args.instances.expanduser().resolve()
    if source.is_file():
        paths = [source]
    elif source.is_dir():
        glob = source.rglob if args.recursive else source.glob
        paths = sorted({p.resolve() for pattern in (args.pattern or ["*"])
                        for p in glob(pattern) if p.is_file()})
    else:
        raise ValueError(f"instance path does not exist: {source}")
    paths = paths[:args.limit]
    if not paths:
        raise ValueError("no instances match the input selection")
    return paths


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def execute(args) -> int:
    solver = args.solver.expanduser().resolve()
    output_root = args.output.expanduser().resolve()
    output = build_output_dir(output_root, args.run_name)
    if not solver.is_file() or not os.access(solver, os.X_OK):
        raise ValueError(f"solver must be an executable file: {solver}")
    if output.exists():
        raise ValueError(f"refusing to reuse existing output directory: {output}")
    if output_root.exists() and not output_root.is_dir():
        raise ValueError(f"output parent must be a directory: {output_root}")
    instances = discover_instances(args)
    api, scheduler_root = load_scheduler(args.scheduler_root)
    numa = args.numa_policy
    if numa == "auto":
        numa = "local" if shutil.which("numactl") else "none"
    launcher = "numactl" if numa == "local" else "taskset"
    if not shutil.which(launcher):
        raise ValueError(f"required launcher not found: {launcher}")
    scheduler = api.CommandScheduler(api.SchedulerConfig(
        workers=args.jobs, default_cutoff_sec=args.timeout,
        terminate_grace_sec=args.terminate_grace, numa_policy=numa,
        force_single_thread_env=True,
    ))
    cpu_pool = scheduler.cpu_pool(min(args.jobs, len(instances)))
    tasks = []
    for index, instance in enumerate(instances):
        digest = hashlib.sha256(str(instance).encode()).hexdigest()[:12]
        task_id = f"{index:06d}-{digest}"
        task_dir = output / "artifacts" / task_id
        log_dir = output / "log" / task_id
        context = {"task_id": task_id, "task_dir": str(task_dir), "work_dir": str(task_dir),
                   "log_dir": str(log_dir), "run_dir": str(output),
                   "instance_stem": instance.stem, "timeout": str(args.timeout)}
        tasks.append(api.CommandTask(
            task_id=task_id,
            argv=build_solver_argv(solver, instance, args.solver_args, context,
                                   args.command_template),
            cwd=task_dir, cutoff_sec=args.timeout,
            metadata={"instance": str(instance), "task_dir": str(task_dir),
                      "log_dir": str(log_dir)},
        ))
    plan = [{"task_id": task.task_id, "instance": task.metadata["instance"],
             "argv": list(task.argv), "cwd": str(task.cwd), "cutoff_sec": task.cutoff_sec,
             "log_dir": task.metadata["log_dir"]}
            for task in tasks]
    manifest = {
        "experiment": EXPERIMENT_NAME, "status": "planned", "created_at": utc_now(),
        "run_name": args.run_name, "output_root": str(output_root), "output_dir": str(output),
        "directory_timestamp_timezone": str(datetime.now().astimezone().tzinfo),
        "command_template": args.command_template,
        "solver": str(solver), "scheduler_root": str(scheduler_root),
        "scheduler_version": getattr(api, "__version__", "unknown"),
        "scheduler_sha256": {name: file_sha256(scheduler_root / name)
                             for name in ("__init__.py", "scheduler.py", "topology.py")},
        "solver_args_raw": args.extra_args, "solver_args": args.solver_args,
        "timeout_sec": args.timeout, "terminate_grace_sec": args.terminate_grace,
        "jobs_requested": args.jobs, "jobs_effective": len(cpu_pool), "numa_policy": numa,
        "cpu_pool": [{"cpu": info.cpu, "numa_node": info.node} for info in cpu_pool],
        "expected": len(tasks), "completed": 0,
        "command": sys.argv, "python": sys.version,
    }
    if args.dry_run:
        print(json.dumps({"run": manifest, "tasks": plan}, ensure_ascii=False, indent=2))
        return 0

    manifest["solver_sha256"] = file_sha256(solver)
    manifest["script_sha256"] = file_sha256(Path(__file__))
    output.mkdir(parents=True, exist_ok=False)
    print(f"Output directory: {output}", flush=True)
    manifest["status"] = "preparing"
    write_json(output / "run.json", manifest)
    counts: dict[str, int] = {}
    try:
        with (output / "tasks.jsonl").open("x", encoding="utf-8") as stream:
            for task, record in zip(tasks, plan):
                task.cwd.mkdir(parents=True, exist_ok=False)
                Path(task.metadata["log_dir"]).mkdir(parents=True, exist_ok=False)
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        with (output / "results.csv").open("x", newline="", encoding="utf-8") as csv_stream, \
                (output / "results.jsonl").open("x", encoding="utf-8") as json_stream:
            writer = csv.DictWriter(csv_stream, fieldnames=CSV_COLUMNS)
            writer.writeheader()
            csv_stream.flush()

            def on_complete(result):
                log_dir = Path(result.task.metadata["log_dir"])
                stdout_file, stderr_file = log_dir / "stdout.log", log_dir / "stderr.log"
                stdout_file.write_text(result.stdout, encoding="utf-8")
                stderr_file.write_text(result.stderr, encoding="utf-8")
                # Never parse interrupted/truncated output as an optimality proof.
                parsed = (parse_solver_result(result.stdout, result.stderr, result.returncode,
                                              Path(result.task.metadata["task_dir"]))
                          if result.state is api.CommandState.EXITED
                          else {"solver_status": str(result.state), "objective": None})
                record = build_summary_row(result, parsed, stdout_file, stderr_file)
                detailed = {**record, "argv": list(result.task.argv),
                            "cwd": str(result.task.cwd), "parsed": parsed}
                write_json(log_dir / "result.json", detailed)
                writer.writerow({column: record.get(column) for column in CSV_COLUMNS})
                csv_stream.flush()
                json_stream.write(json.dumps(detailed, ensure_ascii=False) + "\n")
                json_stream.flush()
                state = str(result.state)
                counts[state] = counts.get(state, 0) + 1
                manifest["completed"] += 1
                print(f"[{manifest['completed']}/{len(tasks)}] {result.task.task_id} "
                      f"{state} rc={result.returncode} {result.wall_sec:.3f}s", flush=True)

            manifest.update(status="running", started_at=utc_now())
            write_json(output / "run.json", manifest)
            scheduler.run(tasks, on_complete=on_complete)
        manifest["status"] = "completed"
        return 1 if counts.get("SPAWN_ERROR") else 0
    except StopExperiment as error:
        manifest.update(status="interrupted", signal=error.signum)
        raise
    except BaseException as error:
        manifest.update(status="failed", error=f"{type(error).__name__}: {error}")
        raise
    finally:
        manifest.update(finished_at=utc_now(), state_counts=counts,
                        unfinished=manifest["expected"] - manifest["completed"])
        write_json(output / "run.json", manifest)


def main() -> int:
    args = parse_args()
    try:
        with stop_signals():
            return execute(args)
    except StopExperiment as error:
        print(f"Stopped by signal {error.signum}; collected results remain in the output directory.",
              file=sys.stderr)
        return 128 + error.signum
    except (OSError, ValueError, RuntimeError, ImportError) as error:
        print(f"experiment error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
