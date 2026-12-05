"""Engine: volumes, snapshots, clones, crash-consistent writes, migration.

Release protocol (the part that must not lose visible blocks)
------------------------------------------------------------
A block whose last reference goes away is **tombstoned**, never freed directly:

1. journal:   append ``release`` intent (phys ids) and fsync
2. commit A:  catalog save in which holders are dropped, maps repointed, and
              zero-ref blocks are moved to ``tombstones`` (still not allocatable)
3. journal:   truncate and fsync (intent is now discharged)
4. commit B:  catalog save that sweeps tombstones onto the free list

Crash analysis:
* before 1 -> block untouched, still live.
* after 1, before 2 -> replay sees intent, block still live: **cancel**; nothing
  is freed.  The operation simply did not happen.
* after 2, before 3 -> replay sees intent, block is a tombstone and no visible
  unit maps it: it is safe to finish the sweep.
* after 3, before 4 -> journal is empty, but tombstones are self-describing;
  recovery sweeps them, re-checking visibility first.
* A tombstoned id is never on the free list, so it can never be reallocated
  between steps 2 and 4.  That is what makes "free a block that a snapshot
  still shows" impossible.

Recovery never frees a block reachable from a visible unit.  If it finds one
tombstoned-but-visible (corruption), it rebuilds the block's references instead
of freeing it.
"""

from __future__ import annotations

import os
from typing import Callable, Optional

from .catalog import Catalog, Unit
from .disk import Counters, Disk
from .journal import Journal
from .util import read_json


NO_CRASH = lambda point: None


def make_payload(block_size: int, phys: int, generation: int, counter: int = 0) -> bytes:
    tag = f"phys={phys}:gen={generation}:n={counter}".encode("ascii")
    return (tag + b"\x00" * block_size)[:block_size]


class Store:
    def __init__(self, root: str, *, block_size: int = 4096,
                 disks: list[tuple[str, int]] | None = None,
                 crash: Callable[[str], Optional[str]] = NO_CRASH,
                 clock: Callable[[], float] = lambda: 0.0) -> None:
        self.root = root
        self.block_size = block_size
        self.crash = crash
        self.clock = clock
        self.counters = Counters()
        self._specs = list(disks or [("d0", 64)])
        catalog_path = os.path.join(root, "catalog.json")
        os.makedirs(os.path.join(root, "disks"), exist_ok=True)
        if os.path.exists(catalog_path):
            try:
                cap = read_json(catalog_path).get("capacity", {})
            except ValueError:
                cap = {}
            for d in cap:
                os.makedirs(os.path.join(root, "disks", d), exist_ok=True)
        self.catalog = Catalog(catalog_path, block_size)
        self.journal = Journal(os.path.join(root, "journal.log"))
        self.disks: dict[str, Disk] = {}
        loaded = self.catalog.load(disks=self._specs)
        for disk in self.catalog.disk_base:
            self._instantiate(disk)
        if not loaded:
            self.catalog.gen = 1
            self.catalog.save(inject=self.crash)
        self.recovery = self._recover()

    # --- lifecycle ------------------------------------------------------
    def close(self) -> None:
        self.journal.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # --- disks ----------------------------------------------------------
    def _instantiate(self, disk: str) -> Disk:
        if disk not in self.disks:
            self.disks[disk] = Disk(self.root, disk, self.block_size,
                                    self.catalog.capacity[disk],
                                    self.catalog.disk_base[disk], self.counters)
        return self.disks[disk]

    def add_disk(self, disk: str, capacity: int) -> None:
        os.makedirs(os.path.join(self.root, "disks", disk), exist_ok=True)
        self._specs.append((disk, capacity))
        self.catalog.register_disk(disk, capacity)
        self._instantiate(disk)
        self._commit()

    def disk_for(self, phys: int) -> Disk:
        return self._instantiate(self.catalog.disk_of(phys))

    # --- commit / journal ----------------------------------------------
    def _commit(self) -> None:
        self.catalog.gen += 1
        self.catalog.seq += 1
        self.catalog.last_txn = {"seq": self.catalog.seq, "gen": self.catalog.gen}
        self.catalog.save(inject=self.crash)
        self.journal.close()

    def _log_release(self, phys_list: list[int]) -> None:
        if not phys_list:
            self._truncate_log()
            return
        self.catalog.seq += 1
        rec = {"type": "release", "phys": sorted(int(p) for p in phys_list)}
        self.journal.append(self.catalog.seq, self.catalog.gen, rec, inject=self.crash)

    def _truncate_log(self) -> None:
        self.journal.reset(inject=self.crash)

    def _finish_releases(self, intents: list[int], *, sweep: bool = True) -> None:
        """Steps 1-4 for blocks that may have just lost their last reference."""
        self._log_release(intents)
        self._commit()             # commit A: tombstone zero-ref blocks
        self._truncate_log()       # step 3
        if sweep:
            self._sweep_commit()   # commit B: tombstones -> free list

    def sweep(self) -> list[str]:
        """Public GC: retire tombstones that recovery or a crash left behind."""
        return self._sweep_commit()

    def _sweep_commit(self) -> list[str]:
        notes = self.catalog.sweep_tombstones()
        self._commit()
        return notes

    # --- volume / snapshot / clone --------------------------------------
    def create_volume(self, label: str | None = None, *, blocks: int = 0,
                      disk: str | None = None) -> str:
        disk = disk or self._specs[0][0]
        vid = label or "vol"
        if vid in self.catalog.units and self.catalog.units[vid].state != "deleted":
            raise ValueError(f"unit {vid} already exists")
        self.catalog.register_disk(disk, self.catalog.capacity[disk])
        u = Unit(id=vid, kind="volume", label=vid,
                 logical_bytes=blocks * self.block_size, disk=disk,
                 map=[f"s{i}" for i in range(blocks)], mapped={})
        for i in range(blocks):
            phys = self.catalog.alloc(disk, vid)
            self._write_block_data(phys, i)
            u.mapped[f"s{i}"] = phys
        self.catalog.units[vid] = u
        self._commit()
        return vid

    def _write_block_data(self, phys: int, counter: int) -> None:
        gen = self.catalog.blocks[phys].generation
        self.disk_for(phys).write_block(phys, make_payload(self.block_size, phys, gen, counter))

    def snapshot(self, vol: str, label: str | None = None,
                 disk: str | None = None) -> str:
        u = self.catalog.require(vol)
        sid = label or f"{vol}-snap"
        if sid in self.catalog.units and self.catalog.units[sid].state != "deleted":
            raise ValueError(f"unit {sid} already exists")
        s = Unit(id=sid, kind="snapshot", label=sid,
                 logical_bytes=u.logical_bytes, map=list(u.map),
                 mapped=dict(u.mapped), parent=vol, disk=disk or u.disk)
        for phys in s.mapped.values():
            self.catalog.share(phys, sid)
        self.catalog.units[sid] = s
        self._commit()
        return sid

    def clone(self, snapshot: str, label: str | None = None,
              disk: str | None = None) -> str:
        s = self.catalog.require(snapshot)
        cid = label or f"{snapshot}-clone"
        if cid in self.catalog.units and self.catalog.units[cid].state != "deleted":
            raise ValueError(f"unit {cid} already exists")
        c = Unit(id=cid, kind="clone", label=cid,
                 logical_bytes=s.logical_bytes, map=list(s.map),
                 mapped=dict(s.mapped), parent=snapshot,
                 disk=disk or s.disk)
        for phys in c.mapped.values():
            self.catalog.share(phys, cid)
        self.catalog.units[cid] = c
        self._commit()
        return cid

    def delete(self, unit_id: str) -> None:
        u = self.catalog.require(unit_id)
        # A snapshot that clones still depend on can be deleted: clones own
        # their references, so their blocks survive.
        u.state = "deleted"
        old_refs = sorted(u.mapped.values())
        for phys in u.mapped.values():
            self.catalog.detach(phys, unit_id)
        for mig in list(self.catalog.migrations.values()):
            if unit_id in mig.units:
                mig.units = [x for x in mig.units if x != unit_id]
                if not mig.units:
                    del self.catalog.migrations[mig.id]
        intents = [p for p in old_refs if p in self.catalog.tombstones]
        self._finish_releases(intents)

    # --- read / write ---------------------------------------------------
    def _resolve(self, unit: Unit, block: int) -> int | None:
        sid = unit.sid_for(block)
        return unit.mapped.get(sid) if sid is not None else None

    def read_block(self, unit_id: str, block: int) -> bytes:
        u = self.catalog.require(unit_id)
        phys = self._resolve(u, block)
        if phys is None:
            return b"\x00" * self.block_size
        return self.disk_for(phys).read_block(phys)

    def write_block(self, unit_id: str, block: int, data: bytes) -> None:
        if len(data) != self.block_size:
            raise ValueError("bad payload size")
        u = self.catalog.require(unit_id)
        if u.kind == "snapshot":
            raise ValueError(f"{unit_id} is a snapshot and immutable")
        sid = u.sid_for(block)
        if sid is None:
            raise IndexError(f"{unit_id} has no block {block}")
        old = u.mapped[sid]
        # Copy-on-write on the unit's home disk: never mutate a shared block.
        new = self.catalog.alloc(u.disk, unit_id)
        self.disk_for(new).write_block(new, data)
        u.mapped[sid] = new
        self.catalog.detach(old, unit_id)
        intent = [old] if old in self.catalog.tombstones else []
        self._finish_releases(intent)
        # If the unit's old block lived on a disk being migrated, the new
        # allocation already landed on the target, so the write "follows" the
        # migration.  No extra bookkeeping is needed.

    # --- recovery -------------------------------------------------------
    def _recover(self) -> dict:
        info = {"dropped_tail": "", "cancelled": 0, "freed": [],
                "migrations_resumed": [], "visible_restored": []}
        # 0. Repair bookkeeping loss before replay: a block a live unit still
        #    maps is never reclaimed, regardless of what the journal says.
        info["visible_restored"] = self.catalog.repair_visible_tombstones()
        records, tail = self.journal.read_records()
        info["dropped_tail"] = tail
        visible = self.catalog.visible_phys()
        for rec in records:
            op = rec.get("op") or {}
            if op.get("type") != "release":
                continue
            for p in (int(x) for x in op.get("phys", [])):
                if p in visible:
                    info["cancelled"] += 1
                    if p in self.catalog.tombstones:
                        info["visible_restored"].append(p)
                        self.catalog.restore_tombstone(p)
                    continue
                # Not visible: only a tombstone is eligible for completion.
                if p in self.catalog.tombstones:
                    info["freed"].append(p)
                    self.catalog.finalize_tombstone(p)
                # Live or already-free blocks: nothing to do.
        # With an empty journal, any remaining tombstone was created by a
        # durable commit A and is safe to sweep (visibility re-checked).
        info["freed"] += self.catalog.sweep_tombstones()
        for mig in list(self.catalog.migrations.values()):
            if mig.state in ("copying", "switching"):
                info["migrations_resumed"].append(mig.id)
        self.catalog.gen += 1
        self.catalog.seq += 1
        self.catalog.save(inject=self.crash)
        self.journal.close()
        self._truncate_log()
        return info
