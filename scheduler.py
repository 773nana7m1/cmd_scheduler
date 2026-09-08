"""NUMA-aware lifecycle manager for independent command-line tasks."""

from __future__ import annotations

import codecs
import math
import os
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from queue import Empty, Queue
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, Sequence, Tuple

from .topology import CpuInfo, select_cpu_pool


_SINGLE_THREAD_ENV = {
    "OMP_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "NUMEXPR_NUM_THREADS": "1",
    "VECLIB_MAXIMUM_THREADS": "1",
}


class SchedulerError(RuntimeError):
    """Raised when the scheduler itself cannot safely continue."""


class CommandState(str, Enum):
    """Process-level outcome; solver-specific statuses are deliberately absent."""

    EXITED = "EXITED"
    TIMEOUT = "TIMEOUT"
    SPAWN_ERROR = "SPAWN_ERROR"

    def __str__(self) -> str:
        return self.value


def _validate_cutoff(value: float | None, name: str) -> None:
    if value is None:
        return
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a finite non-negative number or None")


@dataclass(frozen=True)
class CommandTask:
    """One command and its experiment-owned context."""

    task_id: str
    argv: Sequence[str | os.PathLike[str]]
    cwd: Path | str | os.PathLike[str] | None = None
    env: Mapping[str, str] | None = None
    stdin: str | bytes | None = None
    cutoff_sec: float | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) or not self.task_id:
            raise ValueError("task_id must be a non-empty string")
        if isinstance(self.argv, (str, bytes, os.PathLike)):
            raise TypeError("argv must be a sequence of arguments, not a shell string")

        normalized_argv = []
        for argument in self.argv:
            value = os.fspath(argument)
            if not isinstance(value, str):
                raise TypeError("argv arguments must be strings or string paths")
            if "\x00" in value:
                raise ValueError("argv arguments cannot contain NUL bytes")
            normalized_argv.append(value)
        if not normalized_argv or not normalized_argv[0]:
            raise ValueError("argv must contain a non-empty executable")

        normalized_cwd = None if self.cwd is None else Path(self.cwd)
        if self.env is not None:
            for key, value in self.env.items():
                if not isinstance(key, str) or not isinstance(value, str):
                    raise TypeError("environment keys and values must be strings")
                if "\x00" in key or "=" in key or "\x00" in value:
                    raise ValueError("invalid environment key or value")
        if self.stdin is not None and not isinstance(self.stdin, (str, bytes)):
            raise TypeError("stdin must be str, bytes, or None")
        _validate_cutoff(self.cutoff_sec, "cutoff_sec")

        object.__setattr__(self, "argv", tuple(normalized_argv))
        object.__setattr__(self, "cwd", normalized_cwd)
        object.__setattr__(
            self, "env", None if self.env is None else MappingProxyType(dict(self.env))
        )
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class SchedulerConfig:
    """Configuration shared by every task in one scheduler."""

    workers: int = 1
    default_cutoff_sec: float | None = None
    terminate_grace_sec: float = 5.0
    cpu_list: Sequence[int] | None = None
    numa_policy: str = "local"
    force_single_thread_env: bool = True
    encoding: str = "utf-8"
    decode_errors: str = "replace"

    def __post_init__(self) -> None:
        if isinstance(self.workers, bool) or not isinstance(self.workers, int):
            raise TypeError("workers must be an integer")
        if self.workers <= 0:
            raise ValueError("workers must be positive")
        _validate_cutoff(self.default_cutoff_sec, "default_cutoff_sec")
        if not math.isfinite(self.terminate_grace_sec) or self.terminate_grace_sec < 0:
            raise ValueError("terminate_grace_sec must be finite and non-negative")
        if self.numa_policy not in ("local", "none"):
            raise ValueError("numa_policy must be 'local' or 'none'")
        if not isinstance(self.force_single_thread_env, bool):
            raise TypeError("force_single_thread_env must be a boolean")
        codecs.lookup(self.encoding)
        codecs.lookup_error(self.decode_errors)

        if self.cpu_list is not None:
            cpus = tuple(self.cpu_list)
            if any(isinstance(cpu, bool) or not isinstance(cpu, int) for cpu in cpus):
                raise TypeError("cpu_list must contain integers")
            if len(cpus) < self.workers:
                raise ValueError("cpu_list contains fewer CPUs than workers")
            if len(set(cpus)) != len(cpus):
                raise ValueError("cpu_list contains duplicate CPUs")
            object.__setattr__(self, "cpu_list", cpus)


@dataclass(frozen=True)
class CommandResult:
    """Raw process result returned to experiment-specific code."""

    task: CommandTask
    state: CommandState
    returncode: int | None
    stdout: str
    stderr: str
    wall_sec: float
    cpu: int | None
    numa_node: int | None
    detail: str = ""

    @property
    def timed_out(self) -> bool:
        return self.state is CommandState.TIMEOUT


CompletionCallback = Callable[[CommandResult], None]


class CommandScheduler:
    """Run a fixed task set on distinct physical cores.

    A scheduler instance can be reused for sequential calls to :meth:`run`, but
    concurrent calls on the same instance are rejected.
    """

    def __init__(self, config: SchedulerConfig):
        self.config = config
        self._run_lock = threading.Lock()
        self._active_lock = threading.Lock()
        self._active: dict[int, subprocess.Popen[bytes]] = {}

    def cpu_pool(self, workers: int | None = None) -> Tuple[CpuInfo, ...]:
        """Resolve and validate the CPU pool without running any command."""

        count = self.config.workers if workers is None else workers
        if count <= 0 or count > self.config.workers:
            raise ValueError("requested CPU count is outside configured workers")
        cpu_list = self.config.cpu_list
        return tuple(select_cpu_pool(count, cpu_list))

    def run(
        self,
        tasks: Iterable[CommandTask],
        on_complete: CompletionCallback | None = None,
    ) -> list[CommandResult]:
        """Run all tasks and return results in the original input order.

        ``on_complete`` is called serially by the coordinating thread in actual
        completion order.  It observes completed tasks but cannot submit work.
        """

        if not self._run_lock.acquire(blocking=False):
            raise SchedulerError("this scheduler instance is already running")
        try:
            return self._run_locked(tasks, on_complete)
        finally:
            self._run_lock.release()

    def _run_locked(
        self,
        tasks: Iterable[CommandTask],
        on_complete: CompletionCallback | None,
    ) -> list[CommandResult]:
        task_list = list(tasks)
        if any(not isinstance(task, CommandTask) for task in task_list):
            raise TypeError("tasks must contain only CommandTask objects")
        task_ids = [task.task_id for task in task_list]
        if len(set(task_ids)) != len(task_ids):
            raise ValueError("task_id values must be unique within one run")
        if not task_list:
            return []

        worker_count = min(self.config.workers, len(task_list))
        cpu_pool = self.cpu_pool(worker_count)
        launcher = self._resolve_launcher()

        pending: Queue[tuple[int, CommandTask] | None] = Queue()
        completed: Queue[tuple[int, CommandResult]] = Queue()
        worker_errors: Queue[BaseException] = Queue()
        stop = threading.Event()

        for index, task in enumerate(task_list):
            pending.put((index, task))
        for _ in cpu_pool:
            pending.put(None)

        def worker(cpu: CpuInfo) -> None:
            try:
                while not stop.is_set():
                    item = pending.get()
                    try:
                        if item is None:
                            return
                        if stop.is_set():
                            return
                        index, task = item
                        result = self._run_task(index, task, cpu, launcher)
                        completed.put((index, result))
                    finally:
                        pending.task_done()
            except BaseException as error:
                worker_errors.put(error)
                stop.set()

        threads = [
            threading.Thread(
                target=worker,
                args=(cpu,),
                name=f"command-cpu-{cpu.cpu}",
                daemon=False,
            )
            for cpu in cpu_pool
        ]
        for thread in threads:
            thread.start()

        ordered: list[CommandResult | None] = [None] * len(task_list)
        received = 0
        try:
            while received < len(task_list):
                try:
                    worker_error = worker_errors.get_nowait()
                except Empty:
                    worker_error = None
                if worker_error is not None:
                    raise SchedulerError("scheduler worker failed") from worker_error

                try:
                    index, result = completed.get(timeout=0.1)
                except Empty:
                    continue
                ordered[index] = result
                received += 1
                if on_complete is not None:
                    on_complete(result)
        except BaseException:
            stop.set()
            self._terminate_active()
            raise
        finally:
            stop.set()
            for thread in threads:
                thread.join()

        # Every slot is filled when the normal loop exits.
        return [result for result in ordered if result is not None]

    def _resolve_launcher(self) -> str:
        executable = "numactl" if self.config.numa_policy == "local" else "taskset"
        path = shutil.which(executable)
        if path is None:
            raise SchedulerError(
                f"{executable} is required for numa_policy={self.config.numa_policy!r}"
            )
        return path

    def _bound_argv(
        self, task: CommandTask, cpu: CpuInfo, launcher: str
    ) -> list[str]:
        if self.config.numa_policy == "local":
            return [
                launcher,
                f"--physcpubind={cpu.cpu}",
                "--localalloc",
                *task.argv,
            ]
        return [launcher, "--cpu-list", str(cpu.cpu), *task.argv]

    def _task_environment(self, task: CommandTask) -> dict[str, str]:
        environment = os.environ.copy()
        if task.env is not None:
            environment.update(task.env)
        if self.config.force_single_thread_env:
            environment.update(_SINGLE_THREAD_ENV)
        return environment

    def _run_task(
        self, index: int, task: CommandTask, cpu: CpuInfo, launcher: str
    ) -> CommandResult:
        started = time.monotonic()
        stdin_data: bytes | None
        if isinstance(task.stdin, str):
            stdin_data = task.stdin.encode(self.config.encoding)
        else:
            stdin_data = task.stdin

        try:
            process = subprocess.Popen(
                self._bound_argv(task, cpu, launcher),
                cwd=None if task.cwd is None else os.fspath(task.cwd),
                env=self._task_environment(task),
                stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as error:
            return CommandResult(
                task=task,
                state=CommandState.SPAWN_ERROR,
                returncode=None,
                stdout="",
                stderr="",
                wall_sec=time.monotonic() - started,
                cpu=cpu.cpu,
                numa_node=cpu.node,
                detail=f"cannot start command: {error}",
            )

        with self._active_lock:
            self._active[index] = process

        cutoff = (
            task.cutoff_sec
            if task.cutoff_sec is not None
            else self.config.default_cutoff_sec
        )
        state = CommandState.EXITED
        detail = ""
        try:
            try:
                stdout_bytes, stderr_bytes = process.communicate(
                    input=stdin_data, timeout=cutoff
                )
            except subprocess.TimeoutExpired:
                state = CommandState.TIMEOUT
                forced, stdout_bytes, stderr_bytes = self._terminate_after_timeout(
                    process
                )
                action = "SIGKILL" if forced else "SIGTERM"
                detail = (
                    f"wall-clock cutoff {cutoff:.6f}s exceeded; "
                    f"process group terminated with {action}"
                )
        finally:
            with self._active_lock:
                self._active.pop(index, None)

        return CommandResult(
            task=task,
            state=state,
            returncode=process.returncode,
            stdout=stdout_bytes.decode(
                self.config.encoding, errors=self.config.decode_errors
            ),
            stderr=stderr_bytes.decode(
                self.config.encoding, errors=self.config.decode_errors
            ),
            wall_sec=time.monotonic() - started,
            cpu=cpu.cpu,
            numa_node=cpu.node,
            detail=detail,
        )

    @staticmethod
    def _signal_process_group(process_group: int, sig: int) -> None:
        try:
            os.killpg(process_group, sig)
        except ProcessLookupError:
            return

    @staticmethod
    def _process_group_exists(process_group: int) -> bool:
        try:
            os.killpg(process_group, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def _terminate_after_timeout(
        self, process: subprocess.Popen[bytes]
    ) -> tuple[bool, bytes, bytes]:
        process_group = process.pid
        deadline = time.monotonic() + self.config.terminate_grace_sec
        self._signal_process_group(process_group, signal.SIGTERM)

        try:
            stdout, stderr = process.communicate(
                timeout=self.config.terminate_grace_sec
            )
        except subprocess.TimeoutExpired:
            self._signal_process_group(process_group, signal.SIGKILL)
            stdout, stderr = process.communicate()
            return True, stdout, stderr

        # The group leader can exit while a descendant that redirected its
        # standard streams remains alive.  Check the process group itself for
        # the rest of the grace period instead of trusting only Popen.poll().
        while self._process_group_exists(process_group):
            if time.monotonic() >= deadline:
                self._signal_process_group(process_group, signal.SIGKILL)
                return True, stdout, stderr
            time.sleep(0.02)
        return False, stdout, stderr

    def _terminate_active(self) -> None:
        with self._active_lock:
            processes = list(self._active.values())
        for process in processes:
            self._signal_process_group(process.pid, signal.SIGTERM)

        deadline = time.monotonic() + self.config.terminate_grace_sec
        while any(self._process_group_exists(process.pid) for process in processes):
            if time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        for process in processes:
            if self._process_group_exists(process.pid):
                self._signal_process_group(process.pid, signal.SIGKILL)
