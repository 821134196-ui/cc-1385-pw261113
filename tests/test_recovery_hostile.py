"""Recovery must never free a block a visible unit still maps, even when the
journal/catalog were left inconsistent by construction.

These tests write bad state directly (bypassing normal APIs) to prove the two
defences independently:

1. a release intent whose blocks are still visible is *cancelled*;
2. a tombstoned block that is (impossibly) still visible is *restored*, not
   swept onto the free list.
"""

import json
import os
import unittest

from helpers import new_store, reopen, assert_consistent, content, cleanup


DISKS = [("d0", 40)]
BS = 64


class TestHostileRecovery(unittest.TestCase):
    def setUp(self):
        self.s = new_store(disks=list(DISKS))
        self.v = self.s.create_volume("v", blocks=5)
        self.snap = self.s.snapshot(self.v, "s")
        self.clone = self.s.clone(self.snap, "c")

    def tearDown(self):
        self.s.close(); cleanup(self.s.root)

    def _journal_path(self):
        return os.path.join(self.s.root, "journal.log")

    def _catalog_path(self):
        return os.path.join(self.s.root, "catalog.json")

    def test_release_intent_for_visible_block_is_cancelled(self):
        """Journal says 'free these', but a visible clone still maps them.

        The catalog tombstone was (wrongly) written; recovery must notice the
        block is visible and restore it, never finalize the free.
        """
        from cowstore.util import canonical, record_crc
        s = self.s
        cat = s.catalog
        clone_phys = sorted(cat.units["c"].mapped.values())
        # Simulate the worst interleaving: the catalog commit ran and moved
        # the clone's blocks to tombstones, while the clone map stayed.
        visible_before = clone_phys
        for phys in clone_phys:
            b = cat.blocks.pop(phys)
            cat.tombstones[phys] = {"disk": b.disk, "generation": b.generation}
        cat.gen += 1
        cat.seq += 1
        cat.save()
        # And the journal still carries the release intent.
        op = {"type": "release", "phys": clone_phys}
        seq = cat.seq + 1
        rec = {"seq": seq, "gen": cat.gen - 1, "op": op, "crc": record_crc(seq, op)}
        with open(self._journal_path(), "ab") as fh:
            fh.write((canonical(rec) + "\n").encode())
        s.close()

        s2 = reopen(s.root, disks=list(DISKS))
        assert_consistent(s2)
        self.assertGreaterEqual(len(s2.recovery["visible_restored"]),
                                len(visible_before))
        for phys in visible_before:
            self.assertIn(phys, s2.catalog.blocks, "visible block was freed")
            self.assertNotIn(phys, s2.catalog.tombstones)
            for ids in s2.catalog.free.values():
                self.assertNotIn(phys, ids)
        for b in range(5):
            self.assertEqual(s2.read_block("c", b)[:4], b"phys")
        assert_consistent(s2)
        s2.close()

    def test_tombstoned_but_visible_is_restored_not_freed(self):
        """Even with an empty journal, the sweep re-checks visibility."""
        s = self.s
        cat = s.catalog
        clone_phys = sorted(cat.units["c"].mapped.values())
        for phys in clone_phys:
            b = cat.blocks.pop(phys)
            cat.tombstones[phys] = {"disk": b.disk, "generation": b.generation}
        cat.gen += 1
        cat.seq += 1
        cat.save()
        # Empty journal: recovery has only the tombstones to reason about.
        open(self._journal_path(), "wb").close()
        s.close()

        s2 = reopen(s.root, disks=list(DISKS))
        assert_consistent(s2)
        for phys in clone_phys:
            self.assertIn(phys, s2.catalog.blocks)
            self.assertNotIn(phys, s2.catalog.tombstones)
            for ids in s2.catalog.free.values():
                self.assertNotIn(phys, ids)
        for b in range(5):
            # Contents may be unknown if the tombstoned block's data was
            # already reallocated; here it wasn't, so bytes survive.
            self.assertEqual(s2.read_block("c", b)[:4], b"phys")
        assert_consistent(s2)
        s2.close()

    def test_torn_journal_tail_is_dropped(self):
        from cowstore.util import canonical, record_crc
        s = self.s
        cat = s.catalog
        op = {"type": "release", "phys": [0]}
        seq = cat.seq + 1
        rec = {"seq": seq, "gen": cat.gen, "op": op, "crc": record_crc(seq, op)}
        line = (canonical(rec) + "\n").encode()
        with open(self._journal_path(), "ab") as fh:
            fh.write(line[: len(line) // 2])   # torn tail
        s.close()

        s2 = reopen(s.root, disks=list(DISKS))
        assert_consistent(s2)
        self.assertIn("torn", s2.recovery["dropped_tail"].lower())
        self.assertEqual(s2.read_block("c", 0)[:4], b"phys")
        s2.close()

    def test_bad_checksum_record_is_dropped(self):
        from cowstore.util import canonical, record_crc
        s = self.s
        cat = s.catalog
        op = {"type": "release", "phys": [0]}
        seq = cat.seq + 1
        rec = {"seq": seq, "gen": cat.gen, "op": op, "crc": "deadbeefdeadbeef"}
        with open(self._journal_path(), "ab") as fh:
            fh.write((canonical(rec) + "\n").encode())
        s.close()

        s2 = reopen(s.root, disks=list(DISKS))
        assert_consistent(s2)
        self.assertIn("checksum", s2.recovery["dropped_tail"].lower())
        s2.close()

    def test_visible_block_wrongly_on_free_list_is_reclaimed(self):
        """A visible block present on the free list with intact metadata must be
        taken off the free list, not freed."""
        s = self.s
        cat = s.catalog
        phys = cat.units["c"].mapped["s0"]
        cat.free[cat.blocks[phys].disk].add(phys)
        cat.gen += 1; cat.seq += 1; cat.save()
        s.close()
        s2 = reopen(s.root, disks=list(DISKS))
        self.assertNotIn(phys, s2.catalog.free[s2.catalog.blocks[phys].disk])
        self.assertEqual(s2.read_block("c", 0)[:4], b"phys")
        assert_consistent(s2)
        s2.close()


if __name__ == "__main__":
    unittest.main()
