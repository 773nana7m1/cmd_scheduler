"""Linux CPU topology discovery and physical-core pool selection."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Sequence, Tuple


SYS_CPU = Path("/sys/devices/system/cpu")


@dataclass(frozen=True)
class CpuInfo:
    """One selected logical CPU and the physical core that contains it."""

    cpu: int
    node: int
    siblings: Tuple[int, ...]


def expand_cpu_list(value: str) -> List[int]:
    """Expand Linux CPU-list syntax such as ``0-3,8,10-11``."""

    cpus: List[int] = []
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        if "-" in item:
            first, last = item.split("-", 1)
            try:
                start, end = int(first), int(last)
            except ValueError as error:
                raise ValueError(f"invalid CPU range: {item}") from error
            if start < 0 or start > end:
                raise ValueError(f"invalid CPU range: {item}")
            cpus.extend(range(start, end + 1))
        else:
            try:
                cpu = int(item)
            except ValueError as error:
                raise ValueError(f"invalid CPU number: {item}") from error
            if cpu < 0:
                raise ValueError(f"invalid CPU number: {item}")
            cpus.append(cpu)

    if not cpus:
        raise ValueError("CPU list is empty")
    if len(set(cpus)) != len(cpus):
        raise ValueError("CPU list contains duplicates")
    return cpus


def _read_sysfs(path: Path) -> str:
    try:
        return path.read_text(encoding="ascii").strip()
    except OSError as error:
        raise RuntimeError(f"cannot read {path}: {error}") from error


def discover_online_cpus() -> List[int]:
    """Return CPUs both online and available to the current process."""

    online_path = SYS_CPU / "online"
    if online_path.exists():
        online = set(expand_cpu_list(_read_sysfs(online_path)))
    else:
        count = os.cpu_count()
        if not count:
            raise RuntimeError("cannot determine online CPUs")
        online = set(range(count))

    if hasattr(os, "sched_getaffinity"):
        try:
            online.intersection_update(os.sched_getaffinity(0))
        except OSError as error:
            raise RuntimeError(f"cannot read current CPU affinity: {error}") from error

    if not online:
        raise RuntimeError("no online CPUs are available to this process")
    return sorted(online)


def cpu_node(cpu: int) -> int:
    """Return the NUMA node for a CPU, treating non-NUMA hosts as node zero."""

    cpu_path = SYS_CPU / f"cpu{cpu}"
    nodes = sorted(cpu_path.glob("node[0-9]*"))
    if not nodes:
        return 0
    return int(nodes[0].name[4:])


def _core_identity(cpu: int) -> Tuple[Tuple[object, ...], Tuple[int, ...]]:
    topology = SYS_CPU / f"cpu{cpu}" / "topology"
    siblings_path = topology / "thread_siblings_list"
    if siblings_path.exists():
        siblings = tuple(expand_cpu_list(_read_sysfs(siblings_path)))
        return ("siblings",) + siblings, siblings

    package = _read_sysfs(topology / "physical_package_id")
    core = _read_sysfs(topology / "core_id")
    return ("core", package, core), (cpu,)


def discover_physical_cores() -> List[CpuInfo]:
    """Select one available logical CPU from every available physical core."""

    groups: Dict[Tuple[object, ...], List[int]] = {}
    sibling_sets: Dict[Tuple[object, ...], Tuple[int, ...]] = {}
    for cpu in discover_online_cpus():
        key, siblings = _core_identity(cpu)
        groups.setdefault(key, []).append(cpu)
        sibling_sets[key] = siblings

    cores = []
    for key, available_siblings in groups.items():
        representative = min(available_siblings)
        cores.append(
            CpuInfo(
                cpu=representative,
                node=cpu_node(representative),
                siblings=sibling_sets[key],
            )
        )
    return sorted(cores, key=lambda info: (info.node, info.cpu))


def evenly_spaced(values: Sequence[CpuInfo], count: int) -> List[CpuInfo]:
    """Choose ``count`` entries while spreading them across ``values``."""

    if count < 0 or count > len(values):
        raise ValueError("requested more CPUs than available physical cores")
    if count == 0:
        return []
    if count == len(values):
        return list(values)

    return [
        values[min(int((index + 0.5) * len(values) / count), len(values) - 1)]
        for index in range(count)
    ]


def choose_cpu_pool(workers: int) -> List[CpuInfo]:
    """Choose physical cores evenly across available NUMA nodes."""

    if workers <= 0:
        raise ValueError("worker count must be positive")

    by_node: Dict[int, List[CpuInfo]] = {}
    for info in discover_physical_cores():
        by_node.setdefault(info.node, []).append(info)
    if not by_node:
        raise RuntimeError("no online physical CPUs were discovered")

    capacity = sum(len(cores) for cores in by_node.values())
    if workers > capacity:
        raise ValueError(
            f"worker count {workers} exceeds {capacity} available physical cores"
        )

    # Allocate one worker at a time to the currently least-used NUMA node.  This
    # also handles asymmetric cpusets where one node has fewer available cores.
    quota = {node: 0 for node in by_node}
    for _ in range(workers):
        candidates = [
            node for node, cores in by_node.items() if quota[node] < len(cores)
        ]
        node = min(candidates, key=lambda item: (quota[item], item))
        quota[node] += 1

    pool: List[CpuInfo] = []
    for node in sorted(by_node):
        pool.extend(evenly_spaced(by_node[node], quota[node]))
    return pool


def validate_cpu_pool(cpus: Sequence[int], workers: int) -> List[CpuInfo]:
    """Validate an explicit CPU pool and reject SMT-sibling duplication."""

    if workers <= 0:
        raise ValueError("worker count must be positive")
    if len(cpus) < workers:
        raise ValueError("CPU list contains fewer CPUs than the worker count")

    available = set(discover_online_cpus())
    selected: List[CpuInfo] = []
    seen_cores: set[Tuple[object, ...]] = set()
    for cpu in cpus[:workers]:
        if cpu not in available:
            raise ValueError(f"CPU {cpu} is not available to this process")
        key, siblings = _core_identity(cpu)
        if key in seen_cores:
            raise ValueError(f"CPU list places two workers on physical core {siblings}")
        seen_cores.add(key)
        selected.append(CpuInfo(cpu=cpu, node=cpu_node(cpu), siblings=siblings))
    return selected


def select_cpu_pool(
    workers: int, cpu_list: Sequence[int] | None = None
) -> List[CpuInfo]:
    """Select an automatic or explicitly configured CPU pool."""

    if cpu_list is None:
        return choose_cpu_pool(workers)
    return validate_cpu_pool(cpu_list, workers)
