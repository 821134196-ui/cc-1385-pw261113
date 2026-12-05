# COW block-store prototype

A copy-on-write block store where a volume carries snapshots and clones that
share physical blocks.  It supports moving a volume to a new disk while users
keep deleting snapshots and writing to clones, and it survives crashing at any
point of that hand-off.

Disks are real sparse files under `disks/<id>/blocks.bin`; every read and write
is counted.  There are no dependencies outside the standard library.

## Layout

```
cowstore/
  catalog.py    atomic catalog: units, phys blocks, refcounts, tombstones,
                migration records, free lists, invariant checker
  journal.py    CRC-checked append-only log of release intent (torn-tail safe)
  store.py      volume/snapshot/clone/write/delete + two-phase release + recovery
  migration.py  online migration, `full` vs `active`, resumable
  disk.py       one real file per disk, per-disk byte/op counters
  benchmark.py  move-all vs move-active measurement harness
  crash.py      crash-injection harness
tools/
  bench.py      comparison table (--json for machine output)
  demo.py       hand-off walkthrough with a real crash and restart
tests/          unit, crash-matrix, randomized torture, hostile-recovery
```

Run tests:

```sh
python3 -m unittest discover -s tests -v
```

## Model

* **Unit** — a volume, a snapshot, or a clone. Each has a block map
  (`logical block -> snapshot id`) and `mapped` (`snapshot id -> physical id`).
* **Physical blocks are globally unique.** Each disk owns a disjoint id range,
  so the file offset is `phys - disk_base`.
* **Snapshots and clones copy the parent's map** and register themselves as
  holders of every physical block. Sharing is explicit; there is no base chain
  to resolve on read. A clone keeps working when its snapshot is deleted
  because it holds its own references.
* **Writes are COW per unit.** The unit allocates a new physical block on its
  home disk, writes it, and commits the new mapping plus dropping the old
  reference in one catalog commit. Shared blocks are never written in place.

Catalog invariants (checked after every test and on load):

* `refcount == len(holders)` for every live block;
* a block is live XOR free XOR tombstoned;
* every physical block named by a live unit map is live and held by that unit;
* the block table never contains a zero-ref block in a committed catalog.

## Why a restart can't free a still-visible shared block

Releasing a block is deliberately **two-phase** and never frees directly:

1. append a `release` record to the journal and fsync;
2. **commit A** — one atomic catalog write drops holders, repoints maps, and
   moves zero-ref blocks from the block table to `tombstones` (still not
   allocatable);
3. truncate the journal and fsync;
4. **commit B** — a second atomic catalog write moves tombstones to the free
   list, after re-checking that no visible unit maps them.

Crash at any point:

| crashed | journal | catalog | recovery action |
|---|---|---|---|
| before 1 | old | old | nothing; block still live |
| between 1 and 2 | intent | old | intent verified: blocks visible -> **cancel** |
| between 2 and 3 | intent | tombstones | not visible -> finish free; visible -> **restore** |
| between 3 and 4 | empty | tombstones | sweep, re-checking visibility first |

Three properties make this safe for the hand-off:

* A tombstoned id is never on the free list between commits A and B, so it
  cannot be reallocated while a reference to it may still be in flight.
* Recovery **sweeps every tombstone through a visibility check**. If a live
  clone or snapshot still maps it, recovery rebuilds its holders instead of
  freeing it — the "bookkeeping was lost" repair path.
* A torn or checksum-bad journal tail is dropped, and a torn catalog rename
  leaves the previous generation intact. Neither can look like a successful
  release.

These are exercised directly in `tests/test_recovery_hostile.py`, which
constructs the exact bad states (release intent for visible blocks, tombstoned
block still visible, torn tail, bad CRC) and asserts recovery protects the
clone.

## Migration

`migrate(store, volume, target_disk, strategy)` copies blocks one at a time,
committing a relocation atomically with the repointed maps. A copy is never
released before the target mapping that replaces it is committed, and an
interrupted migration resumes from its persisted record (`migration_resumed`).

The unit set migrated is computed by **block-sharing closure**, not lineage
alone. That matters: when a snapshot is deleted mid-migration, clones pointing
at its blocks must still be moved, and a clone whose `parent` snapshot was
deleted remains reachable through shared holders.

* `full` moves every block in the tree (volume + snapshots + clones).
* `active` moves only the volume's own blocks; snapshot/clone blocks remain on
  the source as *cold* references that still read there.

Writes to a block already relocated follow its new home; writes to a not-yet-
relocated block allocate on the (already flipped) target home disk, so a moving
volume stays writable throughout.

## Measured trade-off

Scenario from `python3 tools/bench.py`: 64 logical blocks of 4 KiB, 3 snapshots
with 2 clones, one private live generation plus distinct snapshot generations.

| | full | active |
|---|---|---|
| blocks copied | 256 | 64 |
| migration bytes (source reads / target writes) | 1024 KiB | 256 KiB |
| source disk live bytes after | 0 | 768 KiB |
| target disk live bytes after | 1024 KiB | 256 KiB |
| blocks left cold on source | 0 | 192 |
| reads after migration | 0 from source, 1280 KiB from target | 1280 KiB from source, 0 from target |

So `active` moves 4x fewer bytes during the copy (256 KiB vs 1 MiB) and leaves
the source holding the snapshot history. That saving is paid back on every
subsequent read of cold data: a full-scan of every snapshot reads 1280 KiB from
the source disk, versus zero source reads under `full` (all of it moved). The
choice is a bet on how hot the snapshot history will be after the move.

## API sketch

```python
store = Store(root, block_size=4096, disks=[("d0", 1024)])
v = store.create_volume("v", blocks=16)
s = store.snapshot(v, "daily")
c = store.clone(s, "dev")
store.write_block(c, 0, b"...")       # COW; snapshot and volume unchanged
store.delete(s)                        # clone keeps its shared blocks
res = migrate(store, v, target="d1", strategy="active")
```

`Store(root, ..., crash=CrashPlan("point"))` injects a crash at a named point;
reopening the same `root` runs recovery.

## Known limits

This is a prototype, not a production store:

* one writer and no concurrent processes (single in-process engine);
* migration copies block-by-block with a catalog commit per block, so the
  commit count (and fsyncs) scale with blocks; no batched extents;
* the catalog is a single JSON document, so its size grows with total blocks;
* `active` never re-homes cold data on its own; a later `full` migration or a
  clone promotion is needed to move it;
* no checksumming of block data itself (only the journal is CRC-protected);
* `CrashInjected` points are explicit; crashes from power loss are modelled as
  "any prefix of operations is durable", which the two-commit release and atomic
  rename implement.
