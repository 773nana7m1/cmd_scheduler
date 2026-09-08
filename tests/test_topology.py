from __future__ import annotations

import unittest
from unittest.mock import patch

from command_scheduler.topology import (
    CpuInfo,
    choose_cpu_pool,
    evenly_spaced,
    expand_cpu_list,
    validate_cpu_pool,
)


class CpuListTests(unittest.TestCase):
    def test_expand_cpu_list(self) -> None:
        self.assertEqual(expand_cpu_list("0-2,5,8-9"), [0, 1, 2, 5, 8, 9])

    def test_expand_cpu_list_rejects_duplicates(self) -> None:
        with self.assertRaisesRegex(ValueError, "duplicates"):
            expand_cpu_list("0-2,2")

    def test_expand_cpu_list_rejects_bad_range(self) -> None:
        with self.assertRaisesRegex(ValueError, "invalid CPU range"):
            expand_cpu_list("4-2")


class PoolSelectionTests(unittest.TestCase):
    def test_evenly_spaced(self) -> None:
        values = [CpuInfo(cpu=i, node=0, siblings=(i, i + 100)) for i in range(8)]
        self.assertEqual(
            [info.cpu for info in evenly_spaced(values, 4)],
            [1, 3, 5, 7],
        )

    @patch("command_scheduler.topology.discover_physical_cores")
    def test_automatic_pool_is_balanced_across_nodes(self, discover) -> None:
        discover.return_value = [
            *(CpuInfo(cpu=i, node=0, siblings=(i, i + 100)) for i in range(8)),
            *(CpuInfo(cpu=i, node=1, siblings=(i, i + 100)) for i in range(8, 16)),
        ]
        pool = choose_cpu_pool(6)
        self.assertEqual([info.node for info in pool], [0, 0, 0, 1, 1, 1])
        self.assertEqual(len({info.siblings for info in pool}), 6)

    @patch("command_scheduler.topology.cpu_node", return_value=0)
    @patch("command_scheduler.topology._core_identity")
    @patch("command_scheduler.topology.discover_online_cpus", return_value=[0, 1, 2])
    def test_explicit_pool_rejects_smt_siblings(
        self, _online, identity, _node
    ) -> None:
        identity.side_effect = lambda cpu: (
            (("siblings", 0, 1), (0, 1))
            if cpu in (0, 1)
            else (("siblings", 2), (2,))
        )
        with self.assertRaisesRegex(ValueError, "physical core"):
            validate_cpu_pool([0, 1], 2)


if __name__ == "__main__":
    unittest.main()
