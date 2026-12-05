"""Randomized crash/restart torture.

Runs random operation sequences with a crash injected at a random point (or no
crash), reopens, repairs via normal recovery, then checks consistency and that
every visible unit still reads bytes (never a short/zero read for a mapped
block).
"""

import io
import random
import unittest

from helpers import new_store, reopen, assert_consistent, content, cleanup
from cowstore.crash import CrashPlan
from cowstore.journal import CrashInjected
from cowstore.migration import migrate


DISKS = [("d0", 40), ("d1", 40)]

OPS = ["write_v", "write_c", "snapshot", "clone", "delete_snap",
       "delete_clone", "migrate_full", "migrate_active", "gc"]


def fresh():
    s = new_store(disks=list(DISKS))
    v = s.create_volume("v", blocks=5)
    snap = s.snapshot(v, "s0")
    clone = s.clone(snap, "c0")
    for b in range(5):
        s.write_block(v, b, content(b))
    return s, v


class TestTorture(unittest.TestCase):
    def test_random_crash_sequences(self):
        rng = random.Random(1234)
        for trial in range(40):
            with self.subTest(trial=trial):
                s, v = fresh()
                crash_point = rng.choice(
                    ["journal_torn", "journal_append", "catalog_pre_rename",
                     "catalog_post_rename", "journal_reset_pre_truncate",
                     "journal_reset_post_truncate", None])
                skip = rng.randrange(0, 3)
                ops = [rng.choice(OPS) for _ in range(rng.randrange(1, 4))]
                state = {"snaps": ["s0"], "clones": ["c0"], "n": 0}

                def run_ops(store, allow_crash):
                    for op in ops:
                        if op == "write_v" and store.catalog.units["v"].state != "deleted":
                            b = rng.randrange(0, 5)
                            store.write_block("v", b, content(0x40 + state["n"] % 32))
                            state["n"] += 1
                        elif op == "write_c" and "c0" in store.catalog.units \
                                and store.catalog.units["c0"].state != "deleted":
                            b = rng.randrange(0, 5)
                            store.write_block("c0", b, content(0x60 + state["n"] % 32))
                            state["n"] += 1
                        elif op == "snapshot" and store.catalog.units["v"].state != "deleted":
                            name = f"s{len(state['snaps'])}"
                            try:
                                store.snapshot("v", name)
                                state["snaps"].append(name)
                            except ValueError:
                                pass
                        elif op == "clone" and "s0" in store.catalog.units \
                                and store.catalog.units["s0"].state != "deleted":
                            name = f"c{len(state['clones'])}"
                            try:
                                store.clone("s0", name)
                                state["clones"].append(name)
                            except ValueError:
                                pass
                        elif op == "delete_snap":
                            for name in state["snaps"]:
                                u = store.catalog.units.get(name)
                                if u and u.state != "deleted":
                                    store.delete(name)
                                    break
                        elif op == "delete_clone":
                            for name in state["clones"]:
                                u = store.catalog.units.get(name)
                                if u and u.state != "deleted":
                                    store.delete(name)
                                    break
                        elif op in ("migrate_full", "migrate_active"):
                            try:
                                migrate(store, "v", target="d1",
                                        strategy=op.split("_")[1])
                            except (KeyError, ValueError):
                                pass
                        elif op == "gc":
                            store.sweep()

                if crash_point is None:
                    run_ops(s, False)
                    target = s
                else:
                    s.crash = CrashPlan(crash_point, skip=skip)
                    try:
                        run_ops(s, True)
                    except CrashInjected:
                        pass
                    s.crash = lambda p: None
                    target = reopen(s.root, disks=list(DISKS))

                assert_consistent(target)
                visible = target.catalog.visible_phys()
                for disk, ids in target.catalog.free.items():
                    self.assertEqual(set(ids) & visible, set(),
                                     f"trial {trial}: visible block on free list")
                self.assertEqual(visible & set(target.catalog.tombstones), set())
                # Every mapped block reads a full block (not a hole).
                for uid, u in target.catalog.live_units().items() if False else \
                        [(uid, u) for uid, u in target.catalog.units.items()
                         if u.state != "deleted"]:
                    for b in range(u.logical_bytes // target.block_size):
                        data = target.read_block(uid, b)
                        self.assertEqual(len(data), target.block_size)
                target.close(); s.close(); cleanup(s.root)


if __name__ == "__main__":
    unittest.main()
