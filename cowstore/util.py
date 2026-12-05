"""Small helpers: canonical JSON, checksums, atomic file replacement, fsync."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def record_crc(seq: int, op: dict) -> str:
    payload = canonical({"seq": seq, "op": op}).encode("utf-8")
    return hashlib.blake2s(payload, digest_size=8).hexdigest()


def fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_file(fh) -> None:
    fh.flush()
    os.fsync(fh.fileno())


def atomic_write_bytes(path: str, data: bytes, *, tmp_suffix: str = ".tmp") -> None:
    """Write *data* to *path* via a sibling temp file + rename.

    The caller is responsible for any crash-injection hooks; this helper only
    performs the file system mechanics.  The rename is the visibility/commit
    point of the catalog.
    """
    tmp = path + tmp_suffix
    with open(tmp, "wb") as fh:
        fh.write(data)
        fsync_file(fh)
    os.replace(tmp, path)
    fsync_dir(os.path.dirname(os.path.abspath(path)))


def atomic_write_json(path: str, obj: dict) -> None:
    atomic_write_bytes(path, (canonical(obj) + "\n").encode("utf-8"))


def read_json(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def tempdir(prefix: str = "cowstore-") -> str:
    return tempfile.mkdtemp(prefix=prefix)
