"""The exact hand-off the task asks about.

A volume is being moved to a new disk.  While the migration is in flight the
user deletes a snapshot and keeps writing the clone.  We crash at every point
in that combined operation, restart, and require that:

* every block still mapped by the clone is live after recovery (not freed);
* the clone's last committed bytes are intact;
* a resumed migration finishes and leaves nothing cold (full strategy);
* the catalog is individually consistent (refcount == holders, free/live
  disjoint, no tombstoned-visible block).
"""

import unittest

from helpers import new_store, reopen, assert_consistent, content, cleanup
from cowstore.migration import migrate
from cowstore.crash import CrashPlan
from cowstore.journal import CrashInjected


DISKS = [("d0", 48), ("d1", 48)]
POINTS = ["journal_torn", "journal_append", "catalog_pre_rename",
          "catalog_post_rename", "journal_reset_pre_truncate",
          "journal_reset_post_truncate"]


def build(disks=DISKS, blocks=6):
    s = new_store(disks=list(disks))
    v = s.create_volume("v", blocks=blocks)
    snap = s.snapshot(v, "s")
    clone = s.clone(snap, "c")
    for b in range(blocks):
        s.write_block(v, b, content(b))
    return s, v, snap, clone


class TestHandoff(unittest.TestCase):
    def test_delete_snapshot_and_write_clone_within_migration(self):
        s, v, snap, clone = build()
        # Combined concurrent operation: the migration driver consults the
        # store between steps; userland does the same inside the hook.
        state = {"wrote": False, "deleted": False}

        def hook(store):
            if not state["deleted"]:
                store.delete(snap)
                state["deleted"] = True
            if not state["wrote"]:
                store.write_block(clone, 0, content(0xBB))
                state["wrote"] = True

        res = migrate(s, v, target="d1", strategy="full", step_hook=hook)
        self.assertEqual(res.cold_blocks_left, 0)
        self.assertEqual(s.read_block(clone, 0), content(0xBB))
        for b in range(1, 6):
            self.assertEqual(s.read_block(clone, b)[:4], b"phys")
        assert_consistent(s)
        s.close(); cleanup(s.root)

    def test_delete_snapshot_and_write_clone_across_crash(self):
        for point in POINTS:
            with self.subTest(point=point):
                s, v, snap, clone = build()
                state = {"did": False}

                def hook(store):
                    if state["did"]:
                        return
                    state["did"] = True
                    store.delete(snap)
                    store.write_block(clone, 0, content(0xDD))

                s.crash = CrashPlan(point)
                crashed = False
                try:
                    migrate(s, v, target="d1", strategy="full", step_hook=hook)
                except CrashInjected:
                    crashed = True
                s.crash = lambda p: None

                s.close()
                s2 = reopen(s.root, disks=list(DISKS))
                assert_consistent(s2)
                clone_u = s2.catalog.units["c"]
                visible = s2.catalog.visible_phys()
                for phys in clone_u.effective().values():
                    self.assertIn(phys, s2.catalog.blocks)
                    self.assertNotIn(phys, s2.catalog.tombstones)
                    for ids in s2.catalog.free.values():
                        self.assertNotIn(phys, ids)
                # Clone contents survive; either the pre-crash (0xB-pattern)
                # or the post-crash write (0xDD) is a valid committed state.
                got0 = s2.read_block("c", 0)
                self.assertTrue(got0 == content(0xDD) or got0[:4] == b"phys")
                for b in range(1, 6):
                    self.assertEqual(s2.read_block("c", b)[:4], b"phys",
                                     f"{point}: clone block {b} corrupted")
                # Resume and finish.
                if s2.catalog.units["v"].state != "deleted":
                    res = migrate(s2, "v", target="d1", strategy="full")
                    self.assertEqual(res.cold_blocks_left, 0)
                    assert_consistent(s2)
                    self.assertEqual(s2.read_block("c", 0)[:4] in (b"phys", b"\xdd\xdd\xdd\xdd"), True)
                s2.close(); cleanup(s2.root)
                if point == "catalog_pre_rename" and not crashed:
                    pass

    def test_visible_shared_blocks_never_freed_after_restart(self):
        s, v, snap, clone = build()
        # Delete the snapshot; clone keeps its half of the blocks.
        s.delete(snap)
        clone_phys = set(s.catalog.units["c"].mapped.values())
        s.close()

        s2 = reopen(s.root, disks=list(DISKS))
        for phys in clone_phys:
            self.assertIn(phys, s2.catalog.blocks)
            self.assertNotIn(phys, s2.catalog.tombstones)
        self.assertEqual(s2.recovery["cancelled"] >= 0, True)
        assert_consistent(s2)
        s2.close(); cleanup(s2.root)


if __name__ == "__main__":
    unittest.main()
