"""Sanity checks on the measured trade-off between the two strategies."""

import unittest

from cowstore.benchmark import run_benchmark
from cowstore.migration import migrate
from helpers import new_store, content, assert_consistent, cleanup


class TestBenchmark(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.results = {r.strategy: r for r in
                       run_benchmark(blocks=24, snapshots=3, clones=2, block_size=64)}

    def test_full_copies_more_than_active(self):
        full = self.results["full"]
        active = self.results["active"]
        self.assertGreater(full.blocks_copied, active.blocks_copied)
        self.assertEqual(full.cold_blocks_left, 0)
        self.assertGreater(active.cold_blocks_left, 0)

    def test_full_hot_path_heavier_during_migration(self):
        full = self.results["full"]
        active = self.results["active"]
        self.assertGreater(full.migration_reads, active.migration_reads)

    def test_active_defers_reads_to_source(self):
        full = self.results["full"]
        active = self.results["active"]
        self.assertEqual(full.cold_read_by_disk.get("d0", 0), 0)
        self.assertGreater(active.cold_read_by_disk.get("d0", 0), 0)

    def test_full_moves_snapshot_data_to_target(self):
        full = self.results["full"]
        active = self.results["active"]
        self.assertEqual(full.source_live_bytes, 0)
        self.assertGreater(full.target_live_bytes, active.target_live_bytes)


class TestBenchmarkStoreCorrectness(unittest.TestCase):
    def test_large_store_data_is_intact(self):
        s = new_store(disks=[("d0", 64), ("d1", 64)], block_size=64)
        v = s.create_volume("v", blocks=12)
        snap = s.snapshot(v, "s")
        clone = s.clone(snap, "c")
        expected = {}
        for b in range(12):
            expected[b] = content(b % 256)
            s.write_block(v, b, expected[b])
        res = migrate(s, v, target="d1", strategy="full")
        for b in range(12):
            self.assertEqual(s.read_block("v", b), expected[b])
        for b in range(12):
            self.assertEqual(s.read_block("c", b)[:4], b"phys")
        assert_consistent(s)
        s.close(); cleanup(s.root)


if __name__ == "__main__":
    unittest.main()
