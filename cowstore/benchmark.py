"""Benchmark: move-all-snapshots vs move-only-active-path.

Both strategies run against real files (one sparse file per disk).  The
harness measures, per trial:

* disk footprint of each disk file (physical, sparse-aware);
* migration cost: bytes read from the source + bytes written to the target;
* post-migration read cost for a workload that touches the live volume and
  a "cold" snapshot/clone, so the active strategy's deferred reads show up.

A benchmark runs the same logical scenario twice (once per strategy) from
fresh directories, so counters are never polluted across runs.
"""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass, field

from .migration import migrate
from .store import Store


@dataclass
class StrategyResult:
    strategy: str
    blocks: int
    snapshots: int
    clones: int
    migrated_bytes: int          # bytes copied during migration
    blocks_copied: int
    source_bytes_after: int      # physical bytes left on source disk file
    target_bytes_after: int      # physical bytes on target disk file
    cold_blocks_left: int
    cold_bytes_left: int
    migration_reads: int
    migration_writes: int
    cold_read_bytes: int         # post-migration source-disk reads (cold path)
    cold_read_ops: int
    live_read_bytes: int
    source_live_bytes: int
    target_live_bytes: int
    source_file_bytes: int
    target_file_bytes: int
    cold_read_by_disk: dict
    seconds: float
    extra: dict = field(default_factory=dict)


class BenchStore:
    """Expose per-disk counters without touching the production Store."""

    def __init__(self, root: str, block_size: int, disks):
        self.root = root
        self.store = Store(root, block_size=block_size, disks=disks,
                           clock=_FakeClock())
        self.block_size = block_size

    def local(self, disk):
        return self.store.disks[disk].local


class _FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _build(root, block_size, blocks, snapshots, clones, disks):
    """One volume whose live path is fully private, with distinct snapshot
    generations behind it.

    Sequence per snapshot: snapshot (captures the current private blocks),
    then rewrite the whole live volume.  The result is that nothing in a
    snapshot is ever shared with the *current* live volume, which is exactly
    the state a long-running volume reaches in practice.
    """
    bs = BenchStore(root, block_size, disks)
    s = bs.store
    v = s.create_volume("v", blocks=blocks)
    # Generation 0 contents for the live volume.
    for b in range(blocks):
        s.write_block(v, b, bytes([(b * 7 + 1) % 256]) * block_size)

    snaps = []
    clns = []
    for i in range(snapshots):
        snap = s.snapshot(v, f"s{i}")
        snaps.append(snap)
        if i < clones:
            clns.append(s.clone(snap, f"c{i}"))
        # Retire the live generation: every live block becomes private.
        for b in range(blocks):
            s.write_block(v, b, bytes([(i + 1) * 13 + b % 256 & 0xFF] * block_size))
    return bs, v, snaps, clns


def run_trial(strategy: str, *, blocks=64, snapshots=3, clones=2,
              block_size=4096, seed_root=None) -> StrategyResult:
    root = seed_root or tempfile.mkdtemp(prefix=f"cowbench-{strategy}-")
    disks = [("d0", 4 * blocks + 8)]
    bs, v, snaps, clns = _build(root, block_size, blocks, snapshots, clones, disks)
    s = bs.store
    s.add_disk("d1", 4 * blocks + 8)          # register the target up front
    d0 = s.disks["d0"].local
    d1 = s.disks["d1"].local
    d0_read0 = d0.read_bytes
    d1_write0 = d1.write_bytes

    result = migrate(s, v, target="d1", strategy=strategy)

    mig_reads = d0.read_bytes - d0_read0
    mig_writes = d1.write_bytes - d1_write0

    # Post-migration read workload: vol live blocks (on target) and cold
    # snapshot/clone blocks (the active strategy leaves these on the source).
    # Live-path read: the volume's blocks (always on the target).
    live0 = d1.read_bytes
    for b in range(blocks):
        s.read_block(v, b)
    live_read_bytes = d1.read_bytes - live0

    # Cold read: snapshot/clone blocks.  Split by where they now live so the
    # active strategy's source-disk I/O is not confused with target I/O.
    reads_before = {name: d.local.read_bytes for name, d in s.disks.items()}
    cold_units = [uid for uid in [*snaps, *clns]
                  if uid in s.catalog.units and s.catalog.units[uid].state != "deleted"]
    for uid in cold_units:
        for b in range(blocks):
            s.read_block(uid, b)
    cold_by_disk = {name: d.local.read_bytes - reads_before[name] for name, d in s.disks.items()}

    live_bytes = {name: 0 for name in s.disks}
    for phys, b in s.catalog.blocks.items():
        live_bytes[b.disk] += block_size
    reclaimed_source = s.disks["d0"].allocated_bytes() - live_bytes.get("d0", 0)

    src_bytes = s.disks["d0"].allocated_bytes()
    tgt_bytes = s.disks["d1"].allocated_bytes()
    source_live = live_bytes.get("d0", 0)
    target_live = live_bytes.get("d1", 0)
    res = StrategyResult(
        strategy=strategy,
        blocks=blocks, snapshots=snapshots, clones=clones,
        migrated_bytes=result.bytes_copied,
        blocks_copied=result.blocks_copied,
        source_bytes_after=src_bytes,
        target_bytes_after=tgt_bytes,
        cold_blocks_left=result.cold_blocks_left,
        cold_bytes_left=result.cold_bytes_left,
        migration_reads=mig_reads,
        migration_writes=mig_writes,
        cold_read_bytes=cold_by_disk.get("d0", 0),
        cold_read_ops=d0.read_ops,
        live_read_bytes=live_read_bytes,
        source_live_bytes=source_live,
        target_live_bytes=target_live,
        source_file_bytes=src_bytes,
        target_file_bytes=tgt_bytes,
        cold_read_by_disk=cold_by_disk,
        seconds=result.seconds,
    )
    errors = s.catalog.check_invariants()
    if errors:
        raise AssertionError("benchmark store inconsistent: " + "; ".join(errors))
    s.close()
    return res, root


def run_benchmark(*, blocks=64, snapshots=3, clones=2, block_size=4096,
                  keep=False) -> list[StrategyResult]:
    out = []
    for strategy in ("full", "active"):
        res, root = run_trial(strategy, blocks=blocks, snapshots=snapshots,
                              clones=clones, block_size=block_size)
        out.append(res)
        if not keep:
            shutil.rmtree(root, ignore_errors=True)
    return out
