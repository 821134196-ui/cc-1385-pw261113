"""Online migration under concurrent user activity, plus crash + resume."""

import unittest

from helpers import new_store, reopen, assert_consistent, content, cleanup
from cowstore.migration import migrate
from cowstore.crash import CrashPlan
from cowstore.journal import CrashInjected


DISKS = [("d0", 64), ("d1", 64)]


class Base(unittest.TestCase):
    def setUp(self):
        self._extra = []
        self.s = new_store(disks=list(DISKS))
        self.v = self.s.create_volume("v", blocks=8)
        self.snap = self.s.snapshot(self.v, "s")
        self.clone = self.s.clone(self.snap, "c")
        for b in range(8):
            self.s.write_block(self.v, b, content(b))

    def tearDown(self):
        for st in [self.s] + getattr(self, "_extra", []):
            try:
                st.close()
            except Exception:
                pass
            cleanup(st.root)

    def check_all_readable(self, store, expect_vol=None):
        for uid in ("v", "s", "c"):
            if uid not in store.catalog.units or store.catalog.units[uid].state == "deleted":
                continue
            for b in range(8):
                data = store.read_block(uid, b)
                self.assertEqual(len(data), store.block_size)
                if uid == "v" and expect_vol is not None:
                    self.assertEqual(data, expect_vol[b])


class TestMigration(Base):
    def test_full_moves_entire_tree(self):
        res = migrate(self.s, "v", target="d1", strategy="full")
        self.assertEqual(res.blocks_copied, 16)   # 8 vol-private + 8 shared
        self.assertEqual(res.cold_blocks_left, 0)
        for uid in ("v", "s", "c"):
            for b in range(8):
                phys = self.s.catalog.units[uid].mapped[f"s{b}"]
                self.assertEqual(self.s.catalog.disk_of(phys), "d1")
        assert_consistent(self.s)

    def test_active_leaves_shared_blocks_cold(self):
        res = migrate(self.s, "v", target="d1", strategy="active")
        self.assertEqual(res.blocks_copied, 8)     # only v's own blocks
        self.assertEqual(res.cold_blocks_left, 8)
        for b in range(8):
            vphys = self.s.catalog.units["v"].mapped[f"s{b}"]
            cphys = self.s.catalog.units["c"].mapped[f"s{b}"]
            self.assertEqual(self.s.catalog.disk_of(vphys), "d1")
            self.assertEqual(self.s.catalog.disk_of(cphys), "d0")   # cold
        self.check_all_readable(self.s, expect_vol=[content(b) for b in range(8)])
        assert_consistent(self.s)

    def test_delete_snapshot_during_full_migration(self):
        def hook(store):
            if store.catalog.units["s"].state != "deleted":
                store.delete("s")
        res = migrate(self.s, "v", target="d1", strategy="full", step_hook=hook)
        # 8 v-private blocks plus 8 originals still held by the clone; the
        # deleted snapshot's blocks are not copied for it.
        self.assertEqual(res.blocks_copied, 16)
        self.assertEqual(res.cold_blocks_left, 0)
        self.assertEqual(self.s.read_block("c", 0)[:4], b"phys")
        self.check_all_readable(self.s, expect_vol=[content(b) for b in range(8)])
        assert_consistent(self.s)

    def test_delete_snapshot_during_active_migration(self):
        def hook(store):
            if store.catalog.units["s"].state != "deleted":
                store.delete("s")
        res = migrate(self.s, "v", target="d1", strategy="active", step_hook=hook)
        self.check_all_readable(self.s, expect_vol=[content(b) for b in range(8)])
        self.assertEqual(self.s.read_block("c", 0)[:4], b"phys")
        assert_consistent(self.s)

    def test_write_clone_during_full_migration(self):
        def hook(store):
            store.write_block("c", 0, content(0xCC))
        res = migrate(self.s, "v", target="d1", strategy="full", step_hook=hook)
        self.assertEqual(self.s.read_block("c", 0), content(0xCC))
        self.check_all_readable(self.s)
        assert_consistent(self.s)

    def test_write_volume_during_active_migration(self):
        written = {}
        def hook(store):
            b = 1
            written[b] = content(0xEE)
            store.write_block("v", b, written[b])
        migrate(self.s, "v", target="d1", strategy="active", step_hook=hook)
        for b in range(8):
            want = written.get(b) if b in written else content(b)
            got = self.s.read_block("v", b)
            if b in written:
                self.assertEqual(got, want)
            else:
                self.assertEqual(got, content(b))
        assert_consistent(self.s)

    def test_restart_mid_migration_and_resume(self):
        commits = {"n": 0}
        orig = self.s._commit
        def commit():
            orig()
            commits["n"] += 1
            if commits["n"] == 6:
                raise CrashInjected("mid-migration")
        self.s._commit = commit
        with self.assertRaises(CrashInjected):
            migrate(self.s, "v", target="d1", strategy="full")
        self.s._commit = orig

        s2 = reopen(self.s.root, disks=list(DISKS))
        assert_consistent(s2)
        self.assertTrue(s2.recovery["migrations_resumed"])
        self._extra = [s2]
        res = migrate(s2, "v", target="d1", strategy="full")
        self.assertTrue(res.resumed)
        # Every visible block ends up on the target after a resumed full move.
        for uid in ("v", "s", "c"):
            for b in range(8):
                phys = s2.catalog.units[uid].mapped[f"s{b}"]
                self.assertEqual(s2.catalog.disk_of(phys), "d1")
        assert_consistent(s2)

    def test_migration_survives_crash_in_copy_loop(self):
        for point in ("journal_append", "journal_torn", "catalog_pre_rename"):
            with self.subTest(point=point):
                self.setUp()
                self.s.crash = CrashPlan(point)
                try:
                    migrate(self.s, "v", target="d1", strategy="full")
                except CrashInjected:
                    pass
                self.s.crash = lambda p: None
                s2 = reopen(self.s.root, disks=list(DISKS))
                self._extra.append(s2)
                assert_consistent(s2)
                if "v" in s2.catalog.units and s2.catalog.units["v"].state != "deleted":
                    res = migrate(s2, "v", target="d1", strategy="full")
                    self.assertEqual(res.cold_blocks_left, 0)
                    assert_consistent(s2)


if __name__ == "__main__":
    unittest.main()
