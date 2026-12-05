"""Compare moving all snapshots vs moving only the active path.

Usage:
    python3 tools/bench.py                 # default scenario
    python3 tools/bench.py --blocks 64 --snapshots 3 --clones 2 --table
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cowstore.benchmark import run_benchmark


def fmt(n):
    return f"{n/1024:.1f} KiB" if n >= 1024 else f"{n} B"


def print_table(results):
    header = ["strategy", "copied blk", "copied bytes", "src-live", "tgt-live",
              "cold blk", "post-mig cold reads"]
    print("  ".join(f"{h:>12}" for h in header))
    for r in results:
        print("  ".join([
            f"{r.strategy:>12}",
            f"{r.blocks_copied:>12}",
            f"{fmt(r.migrated_bytes):>12}",
            f"{fmt(r.source_live_bytes):>12}",
            f"{fmt(r.target_live_bytes):>12}",
            f"{r.cold_blocks_left:>12}",
            f"{fmt(r.cold_read_bytes):>12}",
        ]))
    print()
    for r in results:
        print(f"{r.strategy}: source hot-path reads during copy "
              f"= {fmt(r.migration_reads)}; target writes = {fmt(r.migration_writes)}; "
              f"cold reads split by disk { {k: fmt(v) for k, v in r.cold_read_by_disk.items()} }")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--blocks", type=int, default=64)
    ap.add_argument("--snapshots", type=int, default=3)
    ap.add_argument("--clones", type=int, default=2)
    ap.add_argument("--block-size", type=int, default=4096)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--table", action="store_true")
    args = ap.parse_args()

    results = run_benchmark(blocks=args.blocks, snapshots=args.snapshots,
                            clones=args.clones, block_size=args.block_size)
    if args.json:
        print(json.dumps([r.__dict__ for r in results], indent=2, default=str))
    else:
        print(f"blocks={args.blocks} snapshots={args.snapshots} "
              f"clones={args.clones} block_size={args.block_size}")
        print_table(results)


if __name__ == "__main__":
    main()
