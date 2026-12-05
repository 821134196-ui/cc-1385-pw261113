"""Online migration of one volume's visible tree to a new disk.

Two strategies, selected by the caller:

``full``   copy every block reachable from the volume's visible tree (volume,
           its snapshots, their clones).  After the migration the volume and
           all of its history live on the target disk; cold snapshots no longer
           cost source-disk reads.

``active`` copy only blocks reachable from the volume's own block map.  Snapshot
           and clone blocks stay on the source disk as *cold* references.  Every
           read of a cold block still pays source-disk I/O, which is exactly the
           trade-off this prototype measures.

Both are online: a user may write the volume/clone or delete a snapshot between
steps.  Each copied block is committed atomically with all maps that pointed at
it, so an interrupted migration restarts from its last committed block.

Crash-safety invariant maintained here: a source block is detached from every
unit in the *same* commit that repoints that unit to the target copy.  The
source copy is never freed before its replacement is visible.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Optional

from .catalog import Migration
from .store import Store


@dataclass
class MigrationResult:
    id: str
    strategy: str
    volume: str
    source: str
    target: str
    blocks_copied: int
    bytes_copied: int
    cold_blocks_left: int
    cold_bytes_left: int
    resumed: bool
    seconds: float


def closure(store: Store, root: str) -> set[str]:
    """Live units that belong to *root*'s visible tree.

    Edges used (both, because neither alone is sufficient):

    * lineage: a unit descending from *root*, **including descent through a
      deleted snapshot**.  Snapshot ``s`` may be deleted while clone ``c``
      still exists; ``c.parent == s`` and ``s.parent == root`` still describe
      the tree.  A deleted snapshot is a pass-through node, never a result.
    * sharing: a live unit whose blocks are shared with an already-reached
      unit.  This covers clones created before a snapshot was deleted and
      any tree whose lineage metadata is incomplete.

    The first closure computed at migration start is also persisted on the
    migration record, so a resume does not silently shrink scope.
    """
    cat = store.catalog
    reached: set[str] = {root}
    frontier = [root]
    while frontier:
        uid = frontier.pop()
        u = cat.units.get(uid)
        if u is None:
            continue
        for other_id, other in cat.units.items():
            if other_id in reached:
                continue
            linked = other.parent == uid
            if not linked and other.state != "deleted" and u.state != "deleted":
                shared = set(other.effective().values()) & set(u.effective().values())
                linked = bool(shared)
            if linked:
                reached.add(other_id)
                frontier.append(other_id)
    return {uid for uid in reached
            if cat.units.get(uid) is not None and cat.units[uid].state != "deleted"}


def visible_map(store: Store, unit_ids: set[str]) -> dict[int, set[str]]:
    """phys -> set of units (in unit_ids) mapping it."""
    out: dict[int, set[str]] = {}
    for uid in unit_ids:
        u = store.catalog.units.get(uid)
        if u is None or u.state == "deleted":
            continue
        for phys in u.effective().values():
            out.setdefault(phys, set()).add(uid)
    return out


def migrate(store: Store, vol: str,
            target: str | None = None,
            strategy: str = "full",
            *,
            step_hook: Optional[Callable[[Store], None]] = None,
            resume: bool = True) -> MigrationResult:
    """Copy *vol*'s blocks to *target* (default: a fresh disk on the store)."""
    if strategy not in ("full", "active"):
        raise ValueError("strategy must be 'full' or 'active'")
    cat = store.catalog
    volume = cat.require(vol)
    if volume.kind != "volume":
        raise ValueError("only volumes can be migrated")

    # Find or adopt an in-flight migration for this volume first: the volume's
    # home disk has already been flipped to the target, so the persisted
    # migration record, not ``volume.disk``, is authoritative for the source.
    mig = None
    for m in cat.migrations.values():
        if m.volume == vol and m.strategy == strategy \
                and m.state in ("copying", "switching") and resume:
            if target is None or target == m.target:
                mig = m
                break
    resumed = mig is not None
    if resumed:
        source, target = mig.source, mig.target
        if target not in cat.capacity:
            store.add_disk(target, max(4 * cat.capacity[source], 16))
    else:
        source = volume.disk
        if target is None:
            target = f"d{len(cat.capacity)}"
        if target not in cat.capacity:
            store.add_disk(target, max(4 * cat.capacity[source], 16))
        if target == source:
            raise ValueError("target disk equals source disk")
    start = store.clock()

    full_set = closure(store, vol)
    units = full_set if strategy == "full" else {vol}
    mig_units = sorted(uid for uid in units if cat.units[uid].state != "deleted")

    if mig is None:
        mig = Migration(
            id=f"mig-{vol}-{int(time.time() * 1e6) % 10 ** 9}",
            volume=vol, source=source, target=target, strategy=strategy,
            units=mig_units,
        )
        cat.migrations[mig.id] = mig
        # New writes to the volume land on the target from now on.
        volume.disk = target
        cold = visible_map(store, full_set)
        mig.blocks_total = sum(1 for p in cold if cat.disk_of(p) == source)
        store._commit()
    else:
        # A resumed migration may have lost/added units (snapshot deleted).
        mig.units = sorted(set(mig.units) | {uid for uid in units
                                             if cat.units[uid].state != "deleted"})
        if target not in cat.capacity:
            raise KeyError(f"unknown target disk {target}")

    def work() -> list[int]:
        """Snapshot-discovered work list; the loop re-checks everything.

        Units may appear, disappear, or be written between steps, so this is
        only a hint.  The authoritative decision is per-block, below.
        """
        live_units = {uid for uid in mig.units if cat.units[uid].state != "deleted"}
        if strategy == "active":
            live_units = {uid for uid in live_units if uid == vol}
        mapping = visible_map(store, live_units)
        return sorted(p for p in mapping
                      if cat.disk_of(p) == source and cat.is_live_phys(p))

    # --- per-block copy loop ------------------------------------------
    # Recompute the candidate set after every commit: the units in scope can
    # change (snapshot deleted, clone written) while the migration runs.
    processed: set[int] = set()
    while True:
        if cat.units[vol].state == "deleted":
            break
        candidates = [p for p in work() if p not in processed]
        old = None
        holders: list[str] = []
        full = visible_map(store, closure(store, vol))
        for cand in candidates:
            if not cat.is_live_phys(cand):
                continue
            hs = sorted(uid for uid in full.get(cand, ())
                        if cat.units[uid].state != "deleted")
            if strategy == "active":
                hs = [uid for uid in hs if uid == vol]
            if hs:
                old, holders = cand, hs
                break
            processed.add(cand)   # gone: nothing left to copy
        if old is None:
            break
        payload = store.disk_for(old).read_block(old)
        new, gen = cat.reserve(target)
        store._instantiate(target).write_block(new, payload)
        cat.move_block(old, new, gen, mig, holders)
        mig.blocks_total = max(mig.blocks_total, mig.blocks_done + 1)
        mig.blocks_done += 1
        mig.bytes_copied += store.block_size
        store._commit()
        processed.add(old)
        if step_hook is not None:
            step_hook(store)
        # Source copies that lost their last holder are now tombstones; the
        # regular release protocol retires them after the relocation commit.
        store._finish_releases([old] if old in cat.tombstones else [])
        _crash(store, "migration_step")

    # Point each moved unit's home disk at the target so future allocations
    # (copy-on-write) land there.  Under ``active`` only the volume has moved;
    # cold snapshot/clone units stay homed on the source.
    for uid in (mig.units if strategy == "full" else [vol]):
        u = cat.units.get(uid)
        if u is not None and u.state != "deleted":
            u.disk = target
            u.migration = None
    mig.state = "switching"
    store._commit()
    _crash(store, "migration_switching")
    mig.state = "done"
    store._commit()
    _crash(store, "migration_done")

    # --- report -----------------------------------------------------
    full_map = visible_map(store, closure(store, vol))
    cold = [p for p in full_map if cat.is_live_phys(p) and cat.disk_of(p) == source]
    cold_bytes = len(cold) * store.block_size
    for m in list(cat.migrations.values()):
        if m.state == "done":
            del cat.migrations[m.id]
    return MigrationResult(
        id=mig.id, strategy=strategy, volume=vol, source=source, target=target,
        blocks_copied=mig.blocks_done, bytes_copied=mig.bytes_copied,
        cold_blocks_left=len(cold), cold_bytes_left=cold_bytes,
        resumed=resumed, seconds=store.clock() - start,
    )


def _crash(store: Store, point: str) -> None:
    from .journal import CrashInjected
    action = store.crash(point)
    if action == "crash":
        raise CrashInjected(point)
