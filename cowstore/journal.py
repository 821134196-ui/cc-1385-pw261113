"""Append-only, CRC-checked write-ahead log.

Record format: one JSON object per line.
    {"seq": n, "gen": catalog_gen, "op": {...}, "crc": "..."}
``crc`` covers canonical({"seq": n, "op": {...}}), so a torn tail is detectable
and is dropped wholesale during replay.

The journal never *is* the truth.  It records intent (release lists, migration
relocations) plus the catalog generation it assumed.  Replay is idempotent and
conservative: unresolved intent may restore references, but nothing in the
journal can free a block a visible unit still maps.
"""

from __future__ import annotations

import json
import os
from typing import Callable

from .util import canonical, fsync_file, record_crc


class CrashInjected(RuntimeError):
    """Raised by an injected crash point; never seen in a normal run."""


class Journal:
    def __init__(self, path: str) -> None:
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self._fh = None

    # --- plumbing ---------------------------------------------------------
    def _handle(self):
        if self._fh is None:
            self._fh = open(self.path, "ab+")
        return self._fh

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None

    def reset(self, *, inject: Callable[[str], None]) -> None:
        self.close()
        try:
            inject("journal_reset_pre_truncate")
            with open(self.path, "wb"):
                pass
            inject("journal_reset_post_truncate")
        except CrashInjected:
            self.close()
            raise

    # --- append -----------------------------------------------------------
    def append(self, seq: int, gen: int, op: dict, *, inject: Callable[[str], None]) -> None:
        rec = {"seq": seq, "gen": gen, "op": op, "crc": record_crc(seq, op)}
        data = (canonical(rec) + "\n").encode("utf-8")
        fh = self._handle()
        if inject("journal_torn") == "torn":
            fh.write(data[: max(1, len(data) // 2)])
            fsync_file(fh)
            self.close()
            raise CrashInjected(f"torn journal append seq={seq}")
        fh.write(data)
        inject("journal_append")
        fsync_file(fh)

    # --- read -------------------------------------------------------------
    def read_records(self) -> tuple[list[dict], str]:
        """Return (valid records, reason the tail was dropped)."""
        if not os.path.exists(self.path):
            return [], "no journal"
        with open(self.path, "rb") as fh:
            raw = fh.read()
        records: list[dict] = []
        prev_seq = -1
        reason = ""
        for lineno, line in enumerate(raw.split(b"\n"), 1):
            if not line:
                continue
            try:
                rec = json.loads(line.decode("utf-8"))
                seq = int(rec["seq"])
                op = rec["op"]
                crc = rec["crc"]
            except (ValueError, KeyError, UnicodeDecodeError, TypeError):
                reason = f"line {lineno}: unparsable (torn tail)"
                break
            if seq <= prev_seq:
                reason = f"line {lineno}: out-of-order seq {seq} after {prev_seq}"
                break
            if crc != record_crc(seq, op):
                reason = f"line {lineno}: checksum mismatch"
                break
            rec["seq"] = seq
            rec["gen"] = int(rec.get("gen", 0))
            records.append(rec)
            prev_seq = seq
        return records, reason
