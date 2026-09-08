"""Reusable NUMA-aware scheduler for single-threaded command-line tasks."""

__version__ = "0.1.0"

from .scheduler import (
    CommandResult,
    CommandScheduler,
    CommandState,
    CommandTask,
    SchedulerConfig,
    SchedulerError,
)
from .topology import CpuInfo, expand_cpu_list

__all__ = [
    "CommandResult",
    "CommandScheduler",
    "CommandState",
    "CommandTask",
    "CpuInfo",
    "SchedulerConfig",
    "SchedulerError",
    "__version__",
    "expand_cpu_list",
]
