# command_scheduler

`command_scheduler` is a small reusable Python package for running independent
single-threaded command-line tasks on a NUMA server. It is intended to be the
common execution layer for SAT, MaxSAT, MIP, CP, and other combinatorial
optimization experiments.

The package owns:

- process creation and process-group cleanup;
- one-worker/one-physical-core CPU placement;
- NUMA-local memory placement;
- external wall-clock cutoffs;
- stdin, stdout, stderr, return code, and timing collection;
- completion callbacks for progress reporting.

The caller owns dataset discovery, command construction, solver-specific status
parsing, solver-generated files, and final CSV/JSON output.

## Requirements and setup

- Python 3.10 or newer
- Linux for CPU affinity and NUMA-aware scheduling
- `taskset` for CPU pinning
- `numactl` when `numa_policy="local"` is used

The package has no Python runtime dependencies. Because this checkout is the
package directory itself, run scripts from its parent with the checkout on
`PYTHONPATH`:

```bash
cd ..
PYTHONPATH=. python3 your_script.py
```

The project is intentionally lightweight and currently does not require a
packaging step. If it is used from another checkout, add the repository’s
parent directory to `PYTHONPATH` or install it through the surrounding
project’s packaging configuration.

On systems without `numactl`, use `numa_policy="none"`; the scheduler will
still use `taskset` to pin workers to distinct physical cores.

When cloning this repository, use `command_scheduler` as the checkout directory
name so the package import and test commands below work unchanged:

```bash
git clone https://github.com/773nana7m1/cmd_scheduler.git command_scheduler
```

## Minimal example

```python
from pathlib import Path

from command_scheduler import (
    CommandScheduler,
    CommandState,
    CommandTask,
    SchedulerConfig,
)


solver = Path("/opt/solver/bin/solver").resolve()
instances = [Path("case-a.wcnf"), Path("case-b.wcnf")]
cutoff = 300.0

tasks = [
    CommandTask(
        task_id=instance.name,
        argv=[
            str(solver),
            "--time-limit",
            str(cutoff),
            str(instance.resolve()),
        ],
        # This is the scheduler's hard wall limit. The extra time lets the
        # solver's own cutoff finish normally and flush its output.
        cutoff_sec=cutoff + 10.0,
        metadata={"instance": instance, "setting": "default"},
    )
    for instance in instances
]

scheduler = CommandScheduler(
    SchedulerConfig(
        workers=60,
        default_cutoff_sec=cutoff + 10.0,
        terminate_grace_sec=1.0,
        numa_policy="local",
    )
)


def on_complete(result):
    print(
        result.task.task_id,
        result.state,
        f"{result.wall_sec:.3f}s",
        f"cpu={result.cpu}",
    )


results = scheduler.run(tasks, on_complete=on_complete)
for result in results:
    if result.state is CommandState.TIMEOUT:
        status = "TIMEOUT"
    elif result.state is CommandState.SPAWN_ERROR:
        status = "ERROR"
    elif result.returncode == 0:
        status = "SOLVER_SUCCESS"
    else:
        status = "SOLVER_ERROR"
    print(result.task.task_id, status, result.stdout)
```

Use an argument sequence for `argv`, not a shell command string. If a shell is
really required, make it explicit in the task, for example
`["bash", "-lc", command]`; direct argument vectors are safer and preserve
spaces in paths.

## Public API

### `CommandTask`

`CommandTask` describes one process:

```python
CommandTask(
    task_id="unique-id",
    argv=["solver", "--flag", "instance.wcnf"],
    cwd=Path("/work/case"),
    env={"SOLVER_SETTING": "fast"},
    stdin="optional input",
    cutoff_sec=305.0,
    metadata={"instance": "instance.wcnf", "setting": "fast"},
)
```

`task_id` must be unique within one call to `run()`. `metadata` is not
interpreted by the scheduler and is returned through `result.task`, so the
experiment can associate raw output with its instance and setting.

`stdin=None` means the child receives `EOF` through `DEVNULL`. If stdin is
provided, it may be `str` or `bytes`.

### `SchedulerConfig`

Important options are:

```python
SchedulerConfig(
    workers=60,
    default_cutoff_sec=310.0,
    terminate_grace_sec=1.0,
    numa_policy="local",
    cpu_list=None,
    force_single_thread_env=True,
)
```

- `workers` is the maximum number of simultaneous commands.
- `default_cutoff_sec` is the external hard wall limit. A task-level
  `cutoff_sec` overrides it.
- `terminate_grace_sec` is the time between `SIGTERM` and `SIGKILL` after the
  external cutoff is reached.
- `numa_policy="local"` launches through
  `numactl --physcpubind=CPU --localalloc`.
- `numa_policy="none"` still pins each command through `taskset`, but leaves
  memory placement to the operating system.
- `cpu_list=None` automatically selects one logical CPU per physical core and
  balances selected cores across NUMA nodes. An explicit list is validated for
  online status and SMT-sibling duplication.
- `force_single_thread_env=True` sets common OpenMP/BLAS thread variables to
  one. Solver-specific single-thread options still belong in `argv`.

On the current server, `workers=60` selects 15 physical cores per NUMA node;
`workers=64` selects 16 per node. The scheduler never assigns two active
workers to the two SMT siblings of one physical core.

### `CommandResult`

Each result contains:

```text
task, state, returncode, stdout, stderr, wall_sec, cpu, numa_node, detail
```

`state` is one of:

- `EXITED`: the process exited; the caller interprets its return code and
  output as SAT, UNSAT, optimum, unknown, or solver error;
- `TIMEOUT`: the scheduler's external wall limit expired and the process group
  was terminated;
- `SPAWN_ERROR`: the scheduler could not start the process.

The scheduler deliberately does not assign solver-specific meanings to exit
codes. For example, a SAT/MaxSAT adapter should parse `stdout` and map the
solver's own exit code after checking `state`.

## Cutoff design

There can be two independent limits:

```text
solver-native cutoff  -> placed in argv
scheduler cutoff      -> external process watchdog
```

For a solver that starts its native timer after parsing, the scheduler cutoff
should include parsing allowance. A simple policy is
`solver_cutoff + grace`; a large or heavily shared input filesystem may need a
larger allowance. The scheduler's timer starts when the child process is
started and includes loading, parsing, solving, and output flushing.

When the scheduler limit expires, it sends `SIGTERM` to the complete process
group created with `start_new_session=True`. After `terminate_grace_sec`, it
sends `SIGKILL` if any member remains. This prevents wrapper scripts or solver
children from surviving a timeout.

## Output and files

stdout and stderr are returned as decoded strings in `CommandResult`. They are
currently captured in memory, so very verbose solvers should either reduce
their logging or be given a future file-capture adapter.

Files created by the solver are not managed by this package. Put unique output
paths in `argv` and use a unique `cwd` or output directory for parallel tasks.

## Scheduling model

The first version accepts a complete iterable of tasks:

```python
results = scheduler.run(tasks, on_complete=callback)
```

The task iterable is materialized once, task IDs are checked, and results are
returned in input order. The callback is called serially in completion order;
it is intended for progress output or checkpointing and cannot submit new
tasks. Dynamic task submission can be added later as a separate API if an
adaptive experiment needs it.

A scheduler instance can be reused for sequential `run()` calls. Concurrent
calls on the same instance are rejected.

## Experiment-generation skill

The bundled [command-scheduler-experiments skill](skills/command-scheduler-experiments/SKILL.md)
generates Python experiment scripts using this package. It provides a reusable
runner template, a script generator, and mock-solver smoke checks. Solver
command construction, output parsing, and summary columns are adapted when a
script is generated.

To install the skill locally, run from this repository:

```bash
mkdir -p "${CODEX_HOME:-$HOME/.codex}/skills"
cp -R skills/command-scheduler-experiments "${CODEX_HOME:-$HOME/.codex}/skills/"
```

To generate a script directly:

```bash
python3 skills/command-scheduler-experiments/scripts/create_experiment.py \
  --name my-solver \
  --scheduler-root "$PWD" \
  --output /absolute/project/experiments/run_my_solver.py
```

Generated scripts require `--solver`, `--instances`, `--output`, and
`--timeout`. They also accept concurrency, instance filters, NUMA placement,
and a dry-run option. Put solver-specific arguments last as one quoted string:

```bash
python3 /absolute/project/experiments/run_my_solver.py \
  --solver /absolute/bin/solver \
  --instances /absolute/data \
  --output /absolute/results --run-name setting-a \
  --timeout 310 --jobs 4 --pattern '*.opb' --recursive \
  --dry-run \
  -- '--solver-option value'
```

Replace the example solver option with the solver's actual syntax. The
default command is `[solver, instance, *extra_args]`; a command template can
change that order without changing the experiment script's trailing-argument
interface. A template contains one standalone `{extra_args}` token:

```text
{solver} {extra_args} -i {instance} -o {task_dir}/solution.txt
```

Both the template and extra arguments support task-path placeholders. They
are tokenized before path expansion, so paths containing spaces remain single
arguments. Single-dash options, double-dash options, and `key=value` arguments
are preserved. Commands are executed as argument arrays.

`--output` names a parent directory. Each run creates a new
`YYYYmmdd_HHMMSS_ffffff_label/` directory with `log/` and `artifacts/`
subdirectories; `results.csv`, `results.jsonl`, `tasks.jsonl`, and `run.json`
are written alongside them. Each task has its own working directory and
log files. Summary columns, parsing, filenames, and directory naming can be
adapted independently to an experiment's requirements.

The template checkpoints completed results and routes SIGINT/SIGTERM through
the scheduler's exception cleanup. It requires a finite external cutoff for
every task. See the skill's [adaptation notes](skills/command-scheduler-experiments/references/solver-adaptation.md)
for the current process-cleanup boundaries and output semantics.

The skill retains a machine-local scheduler path as its default. Pass
`--scheduler-root` to the generator or generated runner when using another
checkout, as in the generation example above.

## Tests

From the directory containing this repository:

```bash
python3 -m unittest discover -v -s command_scheduler/tests -t .
```

The tests cover argument validation, stdin/stdout/stderr, environment and
working directory handling, CPU affinity, NUMA pool balancing, SMT-sibling
rejection, task cutoff overrides, process-group timeout cleanup, callback
failure cleanup, result ordering, and scheduler reuse.

To check the skill's generated runner with short mock tasks, run from this
repository:

```bash
python3 skills/command-scheduler-experiments/scripts/smoke_test.py \
  --scheduler-root "$PWD"
```

These checks cover quoted arguments, command templates, task-specific output
files, timestamped directories, custom summary columns, hard timeouts,
SIGINT/SIGTERM, repeated stop signals, and callback failures. They do not run
an experiment dataset.

## Project layout

```text
command_scheduler/
├── __init__.py              # public package API
├── scheduler.py             # process lifecycle and worker scheduling
├── topology.py              # CPU/NUMA topology discovery
├── tests/                   # unit and Linux integration tests
├── skills/command-scheduler-experiments/
│   ├── SKILL.md              # experiment-generation workflow
│   ├── agents/openai.yaml    # skill interface metadata
│   ├── assets/experiment.py  # reusable Python runner template
│   ├── scripts/             # generator and mock-solver smoke checks
│   └── references/           # solver adaptation and execution boundaries
├── README.md
└── .gitignore
```

## Notes for contributors

Keep solver-specific parsing and experiment output outside this package. The
scheduler returns raw process results so callers can decide how to interpret
solver exit codes and output. When adding behavior, include a focused test in
`tests/` and keep commands represented as argument arrays rather than shell
strings.
