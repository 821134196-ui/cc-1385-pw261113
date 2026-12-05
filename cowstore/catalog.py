"""Durable catalog: units (volumes/snapshots/clones), block metadata, free lists,
tombstones and in-progress migrations.

Design decisions
----------------
* A *unit* is any file-like object with a block map: a volume, a snapshot, or a
  clone.  Snapshot/clone creation copies the parent's (sid -> phys) map and adds
  the new unit as a holder of every physical block.  Clones therefore share
  blocks explicitly; there is no base chain to resolve at read time, and a
  snapshot can be deleted at any moment without stranding a clone.
* A physical block id is globally unique.  Each disk owns a disjoint id range
  (``disk_base``); the on-disk file offset is ``phys - base``.
* ``generation`` is a *unique incarnation stamp* handed out at every
  allocation.  Stale handles (phys, generation) are rejected after a block is
  freed and its id reused.
* Blocks whose last reference disappeared are not freed in the same commit.
  They move to ``tombstones`` when the release intent has been logged; a
  second verified commit puts them on the free list.  Recovery only ever
  *cancels* a release, never frees a block reachable from a visible unit.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Optional

from .util import atomic_write_json, read_json


class CatalogCorrupt(RuntimeError):
    pass


@dataclass
class Unit:
    id: str
    kind: str                          # volume | snapshot | clone
    label: str
    logical_bytes: int
    map: list[str] = field(default_factory=list)
    mapped: dict[str, int] = field(default_factory=dict)
    state: str = "ok"                  # ok | moving_owner | moving_delta | deleted
    disk: Optional[str] = None         # home disk; new allocations go here
    parent: Optional[str] = None       # lineage metadata only
    migration: Optional[str] = None

    def sid_for(self, block: int) -> Optional[str]:
        return self.map[block] if block < len(self.map) else None

    def effective(self) -> dict[str, int]:
        """Visible map (copy, so callers can't mutate the catalog accidentally)."""
        return dict(self.mapped)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "logical_bytes": self.logical_bytes,
            "map": self.map,
            "mapped": self.mapped,
            "state": self.state,
            "disk": self.disk,
            "parent": self.parent,
            "migration": self.migration,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Unit":
        return cls(
            id=d["id"],
            kind=d["kind"],
            label=d["label"],
            logical_bytes=d["logical_bytes"],
            map=list(d["map"]),
            mapped=dict(d["mapped"]),
            state=d.get("state", "ok"),
            disk=d.get("disk"),
            parent=d.get("parent"),
            migration=d.get("migration"),
        )


@dataclass
class Block:
    disk: str
    generation: int
    refcount: int
    holders: list[str]
    writing_owner: Optional[str] = None
    write_op: Optional[int] = None

    def add_holder(self, unit: str) -> None:
        if unit not in self.holders:
            self.holders.append(unit)
        self.refcount = len(self.holders)

    def remove_holder(self, unit: str) -> None:
        if unit in self.holders:
            self.holders.remove(unit)
        self.refcount = len(self.holders)

    def to_dict(self) -> dict:
        return {
            "disk": self.disk,
            "generation": self.generation,
            "refcount": self.refcount,
            "holders": self.holders,
            "writing_owner": self.writing_owner,
            "write_op": self.write_op,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Block":
        return cls(
            disk=d["disk"],
            generation=int(d["generation"]),
            refcount=int(d["refcount"]),
            holders=list(d["holders"]),
            writing_owner=d.get("writing_owner"),
            write_op=d.get("write_op"),
        )


@dataclass
class Migration:
    id: str
    volume: str
    source: str
    target: str
    strategy: str                      # full | active
    units: list[str]
    state: str = "copying"             # copying | switching | cleanup | done
    relocated: dict[int, tuple[int, int]] = field(default_factory=dict)  # old -> (new, old generation)
    blocks_total: int = 0
    blocks_done: int = 0
    bytes_copied: int = 0

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "volume": self.volume,
            "source": self.source,
            "target": self.target,
            "strategy": self.strategy,
            "units": list(self.units),
            "state": self.state,
            "relocated": {str(k): [v[0], v[1]] for k, v in self.relocated.items()},
            "blocks_total": self.blocks_total,
            "blocks_done": self.blocks_done,
            "bytes_copied": self.bytes_copied,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Migration":
        return cls(
            id=d["id"],
            volume=d["volume"],
            source=d["source"],
            target=d["target"],
            strategy=d["strategy"],
            units=list(d["units"]),
            state=d.get("state", "copying"),
            relocated={int(k): (int(v[0]), int(v[1])) for k, v in d.get("relocated", {}).items()},
            blocks_total=int(d.get("blocks_total", 0)),
            blocks_done=int(d.get("blocks_done", 0)),
            bytes_copied=int(d.get("bytes_copied", 0)),
        )


class Catalog:
    def __init__(self, path: str, block_size: int) -> None:
        self.path = path
        self.block_size = block_size
        self.gen = 0
        self.seq = 0
        self.next_generation = 1
        self.units: dict[str, Unit] = {}
        self.blocks: dict[int, Block] = {}
        self.free: dict[str, set[int]] = {}
        self.tombstones: dict[int, str] = {}       # phys -> disk, awaiting sweep
        self.migrations: dict[str, Migration] = {}
        self.capacity: dict[str, int] = {}
        self.disk_base: dict[str, int] = {}
        self.last_txn: dict[str, int] = {"seq": 0, "gen": 0}

    # --- disk registry ----------------------------------------------------
    def register_disk(self, disk: str, capacity: int) -> None:
        if disk in self.disk_base:
            if self.capacity[disk] != capacity:
                raise ValueError(f"disk {disk} capacity changed")
            return
        base = 0
        for d in self.disk_base:
            base = max(base, self.disk_base[d] + self.capacity[d])
        self.disk_base[disk] = base
        self.capacity[disk] = capacity
        self.free[disk] = set(range(base, base + capacity))

    def disk_of(self, phys: int) -> str:
        for disk, b in self.disk_base.items():
            if b <= phys < b + self.capacity[disk]:
                return disk
        raise ValueError(f"physical block {phys} belongs to no registered disk")

    def local_of(self, phys: int) -> int:
        return phys - self.disk_base[self.disk_of(phys)]

    def alloc_generation(self) -> int:
        g = self.next_generation
        self.next_generation += 1
        return g

    # --- persistence ------------------------------------------------------
    def load(self, *, disks: list[tuple[str, int]]) -> bool:
        if not os.path.exists(self.path):
            for disk, cap in disks:
                self.register_disk(disk, cap)
            return False
        d = read_json(self.path)
        self.gen = int(d["gen"])
        self.seq = int(d["seq"])
        self.next_generation = int(d["next_generation"])
        self.last_txn = dict(d.get("last_txn", {"seq": self.seq, "gen": self.gen}))
        self.units = {k: Unit.from_dict(v) for k, v in d["units"].items()}
        self.blocks = {int(k): Block.from_dict(v) for k, v in d["blocks"].items()}
        self.tombstones = {int(k): dict(v) for k, v in d.get("tombstones", {}).items()}
        self.migrations = {k: Migration.from_dict(v) for k, v in d.get("migrations", {}).items()}
        self.capacity = {k: int(v) for k, v in d["capacity"].items()}
        self.disk_base = {k: int(v) for k, v in d["disk_base"].items()}
        self.free = {k: set(int(i) for i in v) for k, v in d["free"].items()}
        # Disks introduced after this catalog was written (e.g. a migration
        # target) get fresh, non-overlapping id ranges.
        for disk, cap in disks:
            if disk not in self.disk_base:
                self.register_disk(disk, cap)
            elif self.capacity[disk] != cap:
                raise ValueError(f"disk {disk} capacity changed")
            else:
                self.free.setdefault(disk, set())
        # A visible unit pointing at a *tombstoned* block is repairable: the
        # block data still exists and only its reference bookkeeping was lost.
        # A visible unit pointing at a block that is simply gone is not.
        fatal = [p for p in self.visible_ref_problems() if "missing block" in p]
        visible = self.visible_phys()
        for disk, ids in self.free.items():
            for phys in visible & ids:
                if phys in self.blocks and phys not in self.tombstones:
                    # Data is intact and metadata survived: drop the spurious
                    # free-list entry rather than risking data loss.
                    self.free[disk].discard(phys)
                else:
                    fatal.append(f"visible block {phys} is on the free list")
        if fatal:
            raise CatalogCorrupt("; ".join(fatal))
        return True

    def save(self, *, inject=lambda *_: None) -> None:
        payload = {
            "gen": self.gen,
            "seq": self.seq,
            "next_generation": self.next_generation,
            "last_txn": self.last_txn,
            "capacity": self.capacity,
            "disk_base": self.disk_base,
            "free": {k: sorted(v) for k, v in self.free.items()},
            "tombstones": {str(k): v for k, v in self.tombstones.items()},
            "units": {k: v.to_dict() for k, v in self.units.items()},
            "blocks": {str(k): v.to_dict() for k, v in self.blocks.items()},
            "migrations": {k: v.to_dict() for k, v in self.migrations.items()},
        }
        inject("catalog_pre_rename")
        atomic_write_json(self.path, payload)
        inject("catalog_post_rename")

    # --- unit access ------------------------------------------------------
    def require(self, unit_id: str) -> Unit:
        u = self.units.get(unit_id)
        if u is None:
            raise KeyError(f"unknown unit {unit_id}")
        if u.state == "deleted":
            raise KeyError(f"unit {unit_id} is deleted")
        return u

    def live_units(self) -> list[Unit]:
        return [u for u in self.units.values() if u.state != "deleted"]

    def roots(self) -> list[str]:
        return [u.id for u in self.units.values()
                if u.kind == "volume" and u.state != "deleted"]

    # --- mutation primitives ---------------------------------------------
    def reserve(self, disk: str) -> tuple[int, int]:
        """Take a free physical id without publishing a block table entry.

        Callers reserve before writing data, journal, and commit; an
        uncommitted reservation simply leaves the id on the free list because
        the catalog commit is atomic.
        """
        if not self.free.get(disk):
            raise RuntimeError(f"disk {disk} is full")
        phys = self.free[disk].pop()
        return phys, self.alloc_generation()

    def alloc(self, disk: str, holder: str) -> int:
        phys, gen = self.reserve(disk)
        self.blocks[phys] = Block(
            disk=disk, generation=gen, refcount=1, holders=[holder],
            writing_owner=holder,
        )
        return phys

    def move_block(self, old: int, new: int, generation: int, mig: Migration,
                   unit_ids: list[str]) -> None:
        """Relocate one read-only copy and repoint its *unit_ids* immediately.

        The old block loses exactly the units that are repointed and is only
        collected (tombstoned) once no holder remains.  The units' own maps are
        written in the same catalog commit, so no window exposes a unit whose
        map names a stale block.  ``generation`` is the new incarnation stamp.
        """
        oldb = self.blocks[old]
        newb = Block(disk=self.disk_of(new), generation=generation, refcount=0,
                     holders=[], writing_owner=None)
        for uid in unit_ids:
            u = self.units[uid]
            sids = [s_ for s_, p_ in u.mapped.items() if p_ == old]
            if not sids:
                raise CatalogCorrupt(f"{uid} does not map {old}")
            for sid in sids:
                u.mapped[sid] = new
            newb.add_holder(uid)
            oldb.remove_holder(uid)
            if oldb.writing_owner == uid:
                oldb.writing_owner = oldb.holders[0] if oldb.holders else None
        if not newb.holders:
            raise CatalogCorrupt(f"move of {old} repointed nothing")
        newb.writing_owner = newb.holders[0] if len(newb.holders) == 1 else None
        self.blocks[new] = newb
        mig.relocated[old] = (new, oldb.generation)
        if oldb.refcount == 0:
            self.collect(old)

    def share(self, phys: int, unit_id: str) -> None:
        b = self.blocks.get(phys)
        if b is None:
            raise CatalogCorrupt(f"share of dead block {phys}")
        b.add_holder(unit_id)

    def detach(self, phys: int, unit_id: str) -> None:
        """Remove *unit_id* from a block; collect it if it is the last holder."""
        b = self.blocks.get(phys)
        if b is None:
            return
        b.remove_holder(unit_id)
        if b.writing_owner == unit_id:
            b.writing_owner = b.holders[0] if b.holders else None
        if b.refcount == 0:
            self.collect(phys)

    def collect(self, phys: int) -> None:
        """Move a zero-ref block to tombstones (freed later, after log commit)."""
        b = self.blocks.pop(phys, None)
        if b is None:
            return
        self.tombstones[phys] = {"disk": b.disk, "generation": b.generation}
        self._prune_relocations(phys)

    def _prune_relocations(self, phys: int) -> None:
        """Drop migration entries whose source or destination just died."""
        for mig in self.migrations.values():
            for old, (new, gen) in list(mig.relocated.items()):
                if old == phys or new == phys:
                    del mig.relocated[old]

    def finalize_tombstone(self, phys: int) -> None:
        t = self.tombstones.pop(phys, None)
        if t is None:
            return
        if phys in self.blocks:
            raise CatalogCorrupt(f"tombstoned block {phys} is live")
        self.free[t["disk"]].add(phys)

    def repair_visible_tombstones(self) -> list[int]:
        """Restore every tombstoned block that a live unit still maps."""
        visible = self.visible_phys()
        repaired = []
        for phys in sorted(visible & set(self.tombstones)):
            self.restore_tombstone(phys)
            repaired.append(phys)
        return repaired

    def restore_tombstone(self, phys: int) -> list[str]:
        """Rebuild references for a tombstoned block that is still visible."""
        t = self.tombstones.pop(phys, None)
        if t is None:
            return []
        holders = [u.id for u in self.live_units() if phys in u.effective().values()]
        if not holders:
            raise CatalogCorrupt(f"visible block {phys} has no live holder")
        self.blocks[phys] = Block(
            disk=t["disk"], generation=self.alloc_generation(),
            refcount=len(holders), holders=holders,
            writing_owner=holders[0],
        )
        return holders

    def sweep_tombstones(self) -> list[str]:
        """Free tombstoned blocks, but never one still reachable from a unit.

        If a visible unit maps a tombstoned block, the block's reference
        metadata was lost (the exact failure mode this prototype must survive).
        Instead of freeing it we rebuild its holders from the visible maps.
        """
        notes: list[str] = []
        visible = self.visible_phys()
        for phys, t in list(self.tombstones.items()):
            if phys in self.blocks:
                # Live metadata wins; the tombstone is spurious.
                del self.tombstones[phys]
                notes.append(f"kept {phys}: live metadata present")
                continue
            if phys in visible:
                holders = self.restore_tombstone(phys)
                notes.append(f"protected visible block {phys} (rebuilt {len(holders)} refs)")
                continue
            del self.tombstones[phys]
            self.free[t["disk"]].add(phys)
            notes.append(f"freed {phys}")
        return notes

    def is_live_phys(self, phys: int) -> bool:
        return phys in self.blocks and phys not in self.tombstones

    def visible_phys(self) -> set[int]:
        out: set[int] = set()
        for u in self.live_units():
            out.update(u.effective().values())
        return out

    def visible_ref_problems(self) -> list[str]:
        problems: list[str] = []
        for phys in self.visible_phys():
            if phys in self.tombstones:
                problems.append(f"visible map references tombstoned block {phys}")
            elif phys not in self.blocks:
                problems.append(f"visible map references missing block {phys}")
        return problems

    # --- invariant --------------------------------------------------------
    def check_invariants(self) -> list[str]:
        errors: list[str] = []
        for disk, ids in self.free.items():
            lo, hi = self.disk_base[disk], self.disk_base[disk] + self.capacity[disk]
            for i in ids:
                if i in self.blocks:
                    errors.append(f"free block {i} still in block table")
                if i in self.tombstones:
                    errors.append(f"block {i} both free and tombstoned")
                if not (lo <= i < hi):
                    errors.append(f"free block {i} outside disk {disk}")
        for i, b in self.blocks.items():
            if b.refcount != len(b.holders):
                errors.append(f"block {i}: refcount {b.refcount} != holders {len(b.holders)}")
            if b.refcount <= 0:
                errors.append(f"block {i}: non-positive refcount while live")
            if i in self.free:
                errors.append(f"block {i}: live but also free")
            if i in self.tombstones:
                errors.append(f"block {i}: live but also tombstoned")
            if b.disk not in self.disk_base:
                errors.append(f"block {i}: unregistered disk {b.disk}")
            if b.generation >= self.next_generation:
                errors.append(f"block {i}: generation not below next_generation")
            if b.writing_owner is not None and b.writing_owner not in b.holders:
                errors.append(f"block {i}: owner {b.writing_owner} not a holder")
        for i, t in self.tombstones.items():
            if i in self.blocks or i in self.free.get(t["disk"], ()):
                errors.append(f"tombstone {i} overlaps live/free state")
        for u in self.live_units():
            for sid, phys in u.effective().items():
                b = self.blocks.get(phys)
                if b is None:
                    errors.append(f"{u.id}: maps {sid}->{phys} but block missing")
                    continue
                if u.id not in b.holders:
                    errors.append(f"{u.id}: maps {phys} but is not a holder")
        for mig in self.migrations.values():
            if mig.state == "copying":
                for old, (new, gen) in mig.relocated.items():
                    if new not in self.blocks:
                        errors.append(f"migration {mig.id}: relocated {old}->{new} missing")
                    elif self.blocks[new].generation <= 0:
                        errors.append(f"migration {mig.id}: bad generation on {new}")
        for pid in self.visible_phys():
            if pid not in self.blocks:
                errors.append(f"visible block {pid} missing from block table")
        return errors
