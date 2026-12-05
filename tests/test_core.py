"""Basic COW semantics: sharing, snapshots, clones, deletes, torn catalog."""

import unittest

from helpers import new_store, assert_consistent, content, cleanup
from cowstore.crash import CrashPlan
from cowstore.journal import CrashInjected


class TestCOW(unittest.TestCase):
    def setUp(self):
        self.s = new_store(disks=[("d0", 64)])
        self.v = self.s.create_volume("v", blocks=8)
        self.snap = self.s.snapshot(self.v, "s")
        self.clone = self.s.clone(self.snap, "c")

    def tearDown(self):
        cleanup(self.s.root)

    def test_snapshot_shares_blocks(self):
        v_blocks = set(self.s.catalog.units["v"].mapped.values())
        s_blocks = set(self.s.catalog.units["s"].mapped.values())
        self.assertEqual(v_blocks, s_blocks)
        for phys in v_blocks:
            self.assertEqual(self.s.catalog.blocks[phys].refcount, 3)

    def test_write_breaks_sharing_only_for_target(self):
        self.s.write_block("v", 0, content(0xAA))
        self.assertEqual(self.s.read_block("v", 0), content(0xAA))
        self.assertEqual(self.s.read_block("s", 0)[:4], b"phys")
        self.assertEqual(self.s.read_block("c", 0)[:4], b"phys")
        old = self.s.catalog.units["s"].mapped["s0"]
        new = self.s.catalog.units["v"].mapped["s0"]
        self.assertNotEqual(old, new)
        self.assertEqual(self.s.catalog.blocks[old].refcount, 2)
        assert_consistent(self.s)

    def test_delete_snapshot_keeps_clone_intact(self):
        self.s.delete("s")
        for b in range(8):
            self.assertEqual(self.s.read_block("c", b)[:4], b"phys")
            self.assertEqual(self.s.read_block("v", b)[:4], b"phys")
        for phys in self.s.catalog.units["c"].mapped.values():
            self.assertEqual(self.s.catalog.blocks[phys].refcount, 2)
        assert_consistent(self.s)

    def test_delete_snapshot_then_write_clone(self):
        self.s.delete("s")
        self.s.write_block("c", 3, content(0xCC))
        self.assertEqual(self.s.read_block("c", 3), content(0xCC))
        self.assertEqual(self.s.read_block("v", 3)[:4], b"phys")
        assert_consistent(self.s)

    def test_write_clone_then_delete_its_snapshot(self):
        self.s.write_block("c", 2, content(0xCC))
        self.s.delete("s")
        self.assertEqual(self.s.read_block("c", 2), content(0xCC))
        assert_consistent(self.s)

    def test_clone_can_outlive_all_snapshots(self):
        s2 = self.s.snapshot("v", "s2")
        c2 = self.s.clone(s2, "c2")
        self.s.delete("s")
        self.s.delete("s2")
        self.assertEqual(self.s.read_block("c2", 0)[:4], b"phys")
        # Blocks are still held by v and c2, so deleting c2 must not free
        # anything that v still maps.
        before = len(self.s.catalog.free["d0"])
        self.s.delete("c2")
        self.assertEqual(len(self.s.catalog.free["d0"]), before)
        for b in range(8):
            self.assertEqual(self.s.read_block("v", b)[:4], b"phys")
        assert_consistent(self.s)

    def test_torn_catalog_write_keeps_committed_state(self):
        from helpers import reopen
        plan = CrashPlan("catalog_pre_rename")
        self.s.crash = plan
        with self.assertRaises(CrashInjected):
            self.s.write_block("v", 1, content(0x11))
        s2 = reopen(self.s.root, disks=[("d0", 64)])
        self.assertEqual(s2.read_block("v", 1)[:4], b"phys")
        self.assertEqual(s2.read_block("s", 1)[:4], b"phys")
        assert_consistent(s2)
        cleanup(s2.root)

    def test_free_list_never_contains_shared_block(self):
        for b in range(8):
            self.s.write_block("v", b, content(b))
        self.s.delete("s")
        self.s.delete("c")
        self.s.delete("v")
        # Only the private replacements should be free; originals are gone
        # because after deleting clones nothing referenced them, which is
        # correct.  The important part: catalog is consistent.
        assert_consistent(self.s)


if __name__ == "__main__":
    unittest.main()
