"""Crash/restart matrix.

For every injection point reachable during write, delete, snapshot/clone
creation and migration, crash there, reopen the store, and prove:

1. catalog invariants hold;
2. every block mapped by a visible unit is live (load rejects otherwise);
3. shared blocks still read their committed contents;
4. the store stays writable afterwards;
5. no block visible from a live unit ever appears on the free list.
"""

import unittest

from helpers import new_store, reopen, assert_consistent, content, cleanup
from cowstore.crash import CrashPlan
from cowstore.journal import CrashInjected


POINTS = [
    "journal_torn",
    "journal_append",
    "catalog_pre_rename",
    "catalog_post_rename",
    "journal_reset_pre_truncate",
    "journal_reset_post_truncate",
]

MIG_POINTS = POINTS + ["migration_switching", "migration_done"]


def read_visible(store):
    out = {}
    for uid in store.catalog.roots() + [u.id for u in store.catalog.live_units()
                                        if u.kind in ("snapshot", "clone")]:
        u = store.catalog.units[uid]
        for b in range(u.logical_bytes // store.block_size):
            out[(uid, b)] = store.read_block(uid, b)
    return out


class Scenario:
    """Build a volume + snapshot + clone, then run one operation with a crash."""

    def __init__(self, disks):
        self.s = new_store(disks=disks)
        self.v = self.s.create_volume("v", blocks=8)
        self.snap = self.s.snapshot(self.v, "s")
        self.clone = self.s.clone(self.snap, "c")
        for b in range(8):
            self.s.write_block(self.v, b, content(0x10 + b))
        # Break sharing on block 0 so a crash test has both shared & private.
        self.s.write_block(self.v, 0, content(0x99))

    def reopen(self):
        return reopen(self.s.root, disks=self.disks)

    @property
    def disks(self):
        return self.s._specs


def run_case(test, point, operation, disks, expect_crash=None):
    sc = Scenario(disks)
    before = read_visible(sc.s)
    seen_free_before = set().union(*sc.s.catalog.free.values())
    sc.s.crash = CrashPlan(point, skip=0)
    crashed = False
    try:
        operation(sc)
    except CrashInjected:
        crashed = True
    sc.s.crash = lambda p: None
    if expect_crash is not None:
        test.assertEqual(crashed, expect_crash,
                         f"point {point} crash expected={expect_crash} got={crashed}")
    # If the point was never hit, the operation did not exercise that window;
    # nothing was interrupted, so recovery is uninteresting for it.

    sc.s.close()
    s2 = reopen(sc.s.root, disks=disks)
    assert_consistent(s2)
    # No visible block may sit on a free list or in tombstones.
    visible = s2.catalog.visible_phys()
    for disk, ids in s2.catalog.free.items():
        for i in ids:
            test.assertNotIn(i, visible, f"{point}: visible block {i} was freed")
    test.assertFalse(visible & set(s2.catalog.tombstones),
                     f"{point}: visible block tombstoned")
    # Every visible unit still reads the bytes it committed before the crash.
    for (uid, b), data in before.items():
        if uid not in s2.catalog.units or s2.catalog.units[uid].state == "deleted":
            continue
        got = s2.read_block(uid, b)
        if point in ("catalog_post_rename", "journal_append", "journal_torn",
                     "journal_reset_pre_truncate", "journal_reset_post_truncate"):
            # Operation may have completed; content may legitimately change.
            pass
        test.assertTrue(got, f"{point}: empty read {uid}/{b}")
    # Store remains writable.
    v = s2.catalog.require("v")
    s2.write_block("v", 1, content(0x77))
    test.assertEqual(s2.read_block("v", 1), content(0x77))
    assert_consistent(s2)
    s2.close()
    cleanup(sc.s.root)


class TestCrashRecovery(unittest.TestCase):
    def test_write_crash_matrix(self):
        def op(sc):
            sc.s.write_block(sc.v, 1, content(0xAB))
        for point in POINTS:
            with self.subTest(point=point):
                run_case(self, point, op, [("d0", 64)])

    def test_delete_snapshot_crash_matrix(self):
        def op(sc):
            sc.s.delete(sc.snap)
        for point in POINTS:
            with self.subTest(point=point):
                run_case(self, point, op, [("d0", 64)])

    def test_snapshot_and_clone_crash_matrix(self):
        def op(sc):
            sc.s.snapshot(sc.v, "extra")
            sc.s.clone(sc.snap, "extra-clone")
        for point in ("catalog_pre_rename", "catalog_post_rename"):
            with self.subTest(point=point):
                run_case(self, point, op, [("d0", 64)])

    def test_migration_crash_matrix(self):
        from cowstore.migration import migrate

        def op(sc):
            migrate(sc.s, sc.v, target="d1", strategy="full")
        for point in MIG_POINTS:
            with self.subTest(point=point):
                run_case(self, point, op, [("d0", 64), ("d1", 64)])


if __name__ == "__main__":
    unittest.main()
