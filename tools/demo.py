"""Walk through the hand-off scenario with crash injection.

Builds a volume + snapshot + clone, deletes the snapshot and writes the clone
while a migration is in flight, crashes, and shows what restart restores.
"""

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cowstore.crash import CrashPlan
from cowstore.journal import CrashInjected
from cowstore.migration import migrate
from cowstore.store import Store


ROOT = tempfile.mkdtemp(prefix="cow-demo-")
DISKS = [("d0", 32), ("d1", 32)]
BS = 64


def show(store, label):
    print(f"\n[{label}]")
    for uid, u in store.catalog.units.items():
        if u.state == "deleted":
            continue
        print(f"  {uid:4} {u.kind:8} disk={u.disk} blocks={len(u.mapped)}")
    print(f"  live blocks={len(store.catalog.blocks)} "
          f"free={ {d: len(v) for d, v in store.catalog.free.items()} } "
          f"tombstones={len(store.catalog.tombstones)}")
    errs = store.catalog.check_invariants()
    print(f"  invariants: {'OK' if not errs else errs}")


def main():
    s = Store(ROOT, block_size=BS, disks=DISKS)
    v = s.create_volume("v", blocks=8)
    snap = s.snapshot(v, "s")
    clone = s.clone(snap, "c")
    for b in range(8):
        s.write_block(v, b, bytes([b]) * BS)
    show(s, "initial")

    wrote = {"done": False}
    def hook(store):
        if wrote["done"]:
            return
        wrote["done"] = True
        store.delete(snap)
        store.write_block(clone, 0, b"C" * BS)
        print("  (mid-migration user action: deleted snapshot s, wrote clone c[0])")

    s.crash = CrashPlan("migration_step", skip=1)
    try:
        migrate(s, v, target="d1", strategy="full", step_hook=hook)
    except CrashInjected as e:
        print(f"\n  CRASH during migration: {e}")
    s.crash = lambda p: None
    s.close()

    s2 = Store(ROOT, block_size=BS, disks=DISKS)
    print(f"\n  restart recovery: {s2.recovery}")
    show(s2, "after restart")
    print("  clone block 0 is", "written data" if s2.read_block("c", 0) == b"C" * BS
          else "its original snapshot data")
    assert s2.catalog.check_invariants() == []

    res = migrate(s2, "v", target="d1", strategy="full")
    print(f"\n  resumed migration: {res.blocks_copied} blocks copied, "
          f"{res.cold_blocks_left} cold left")
    show(s2, "migration complete")
    s2.close()
    shutil.rmtree(ROOT)


if __name__ == "__main__":
    main()
