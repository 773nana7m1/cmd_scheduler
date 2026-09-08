from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

from command_scheduler import (
    CommandScheduler,
    CommandState,
    CommandTask,
    SchedulerConfig,
)
from command_scheduler.topology import discover_physical_cores


class TaskValidationTests(unittest.TestCase):
    def test_shell_string_is_rejected(self) -> None:
        with self.assertRaisesRegex(TypeError, "shell string"):
            CommandTask(task_id="bad", argv="echo unsafe")

    def test_invalid_cutoff_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "cutoff_sec"):
            CommandTask(task_id="bad", argv=["true"], cutoff_sec=-1)

    def test_duplicate_task_ids_are_rejected(self) -> None:
        scheduler = CommandScheduler(
            SchedulerConfig(workers=1, numa_policy="none")
        )
        task = CommandTask(task_id="same", argv=["true"])
        with self.assertRaisesRegex(ValueError, "unique"):
            scheduler.run([task, task])

    def test_empty_run_needs_no_platform_launcher(self) -> None:
        scheduler = CommandScheduler(
            SchedulerConfig(workers=1, numa_policy="none")
        )
        self.assertEqual(scheduler.run([]), [])


@unittest.skipUnless(shutil.which("taskset"), "taskset is required")
class SchedulerIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cores = discover_physical_cores()
        if not cls.cores:
            raise unittest.SkipTest("no physical CPU is available")

    def scheduler(
        self,
        workers: int = 1,
        cutoff: float | None = 2.0,
        grace: float = 0.5,
    ) -> CommandScheduler:
        if len(self.cores) < workers:
            self.skipTest(f"test requires {workers} physical cores")
        return CommandScheduler(
            SchedulerConfig(
                workers=workers,
                default_cutoff_sec=cutoff,
                terminate_grace_sec=grace,
                cpu_list=tuple(info.cpu for info in self.cores[:workers]),
                numa_policy="none",
            )
        )

    def test_captures_streams_stdin_environment_cwd_and_affinity(self) -> None:
        code = """
import os
import sys
print(os.getcwd())
print(os.environ["TEST_SCHEDULER_VALUE"])
print(os.environ["OMP_NUM_THREADS"])
print(",".join(str(cpu) for cpu in sorted(os.sched_getaffinity(0))))
print(sys.stdin.read())
print("stderr-text", file=sys.stderr)
"""
        with tempfile.TemporaryDirectory() as directory:
            task = CommandTask(
                task_id="streams",
                argv=[sys.executable, "-c", code],
                cwd=directory,
                env={"TEST_SCHEDULER_VALUE": "present", "OMP_NUM_THREADS": "99"},
                stdin="input-text",
                metadata={"setting": "test"},
            )
            result = self.scheduler().run([task])[0]

        lines = result.stdout.splitlines()
        self.assertEqual(result.state, CommandState.EXITED)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(lines[0], directory)
        self.assertEqual(lines[1:3], ["present", "1"])
        self.assertEqual(lines[3], str(result.cpu))
        self.assertEqual(lines[4], "input-text")
        self.assertEqual(result.stderr.strip(), "stderr-text")
        self.assertEqual(result.task.metadata["setting"], "test")

    def test_nonzero_exit_is_still_a_process_exit(self) -> None:
        task = CommandTask(
            task_id="nonzero",
            argv=[
                sys.executable,
                "-c",
                "import sys; print('solver-error', file=sys.stderr); sys.exit(7)",
            ],
        )
        result = self.scheduler().run([task])[0]
        self.assertEqual(result.state, CommandState.EXITED)
        self.assertEqual(result.returncode, 7)
        self.assertIn("solver-error", result.stderr)

    def test_spawn_error_is_returned_as_data(self) -> None:
        task = CommandTask(
            task_id="spawn-error",
            argv=[sys.executable, "-c", "print('unreachable')"],
            cwd="/this/path/does/not/exist/command-scheduler",
        )
        result = self.scheduler().run([task])[0]
        self.assertEqual(result.state, CommandState.SPAWN_ERROR)
        self.assertIsNone(result.returncode)
        self.assertIn("cannot start command", result.detail)

    def test_task_cutoff_overrides_default(self) -> None:
        task = CommandTask(
            task_id="timeout",
            argv=[sys.executable, "-c", "import time; time.sleep(10)"],
            cutoff_sec=0.1,
        )
        result = self.scheduler(cutoff=5.0, grace=0.2).run([task])[0]
        self.assertEqual(result.state, CommandState.TIMEOUT)
        self.assertTrue(result.timed_out)
        self.assertLess(result.wall_sec, 2.0)
        self.assertIn("cutoff 0.100000s", result.detail)

    def test_timeout_signals_the_whole_process_group(self) -> None:
        child_code = """
import pathlib
import signal
import sys
import time

ready = pathlib.Path(sys.argv[1])
terminated = pathlib.Path(sys.argv[2])

def handle_term(_signum, _frame):
    terminated.write_text("terminated", encoding="utf-8")

signal.signal(signal.SIGTERM, handle_term)
ready.write_text("ready", encoding="utf-8")
time.sleep(30)
"""
        parent_code = f"""
import pathlib
import subprocess
import sys
import time

ready = pathlib.Path(sys.argv[1])
child = subprocess.Popen([sys.executable, "-c", {child_code!r}, *sys.argv[1:]])
deadline = time.monotonic() + 2
while not ready.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
print("child-ready", flush=True)
time.sleep(30)
"""
        with tempfile.TemporaryDirectory() as directory:
            ready = Path(directory) / "ready"
            terminated = Path(directory) / "terminated"
            task = CommandTask(
                task_id="process-group",
                argv=[sys.executable, "-c", parent_code, str(ready), str(terminated)],
                cutoff_sec=0.5,
            )
            result = self.scheduler(grace=0.5).run([task])[0]
            deadline = time.monotonic() + 1
            while not terminated.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(terminated.exists())

        self.assertEqual(result.state, CommandState.TIMEOUT)
        self.assertIn("child-ready", result.stdout)
        self.assertIn("SIGKILL", result.detail)

    def test_results_use_input_order_and_callback_uses_completion_order(self) -> None:
        tasks = [
            CommandTask(
                task_id="slow",
                argv=[
                    sys.executable,
                    "-c",
                    "import time; time.sleep(0.5); print('slow')",
                ],
            ),
            CommandTask(
                task_id="fast",
                argv=[
                    sys.executable,
                    "-c",
                    "import time; time.sleep(0.01); print('fast')",
                ],
            ),
        ]
        completion_order: list[str] = []
        results = self.scheduler(workers=2).run(
            tasks,
            on_complete=lambda result: completion_order.append(result.task.task_id),
        )
        self.assertEqual([result.task.task_id for result in results], ["slow", "fast"])
        self.assertEqual(completion_order, ["fast", "slow"])

    def test_callback_failure_terminates_other_active_tasks(self) -> None:
        tasks = [
            CommandTask(
                task_id="callback-first",
                argv=[sys.executable, "-c", "print('done')"],
            ),
            CommandTask(
                task_id="long-running",
                argv=[sys.executable, "-c", "import time; time.sleep(30)"],
            ),
        ]

        def fail_callback(_result) -> None:
            raise RuntimeError("callback failed")

        started = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "callback failed"):
            self.scheduler(workers=2, grace=0.2).run(
                tasks, on_complete=fail_callback
            )
        self.assertLess(time.monotonic() - started, 2.0)

    def test_scheduler_instance_can_be_reused(self) -> None:
        scheduler = self.scheduler()
        first = scheduler.run(
            [CommandTask(task_id="first", argv=[sys.executable, "-c", "print(1)"])]
        )
        second = scheduler.run(
            [CommandTask(task_id="second", argv=[sys.executable, "-c", "print(2)"])]
        )
        self.assertEqual(first[0].stdout.strip(), "1")
        self.assertEqual(second[0].stdout.strip(), "2")

    def test_command_owned_file_is_left_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "solver-output.txt"
            code = (
                "from pathlib import Path; "
                "Path('solver-output.txt').write_text('model', encoding='utf-8'); "
                "print('done')"
            )
            task = CommandTask(
                task_id="file",
                argv=[sys.executable, "-c", code],
                cwd=directory,
                metadata={"output": str(output)},
            )
            result = self.scheduler().run([task])[0]
            self.assertEqual(output.read_text(encoding="utf-8"), "model")
            self.assertEqual(result.stdout.strip(), "done")


if __name__ == "__main__":
    unittest.main()
