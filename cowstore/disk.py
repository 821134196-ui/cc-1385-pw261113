"""A disk emulated by one real sparse file.  Reads and writes are counted.

Physical block ids are global; each disk owns ``[base, base+capacity)`` so the
file offset of a block is ``(phys - base) * block_size``.
"""

from __future__ import annotations

import os


class Counters:
    def __init__(self) -> None:
        self.read_bytes = 0
        self.write_bytes = 0
        self.read_ops = 0
        self.write_ops = 0

    def snapshot(self) -> dict:
        return {
            "read_bytes": self.read_bytes,
            "write_bytes": self.write_bytes,
            "read_ops": self.read_ops,
            "write_ops": self.write_ops,
        }

    def merge(self, other: "Counters") -> None:
        for k, v in other.snapshot().items():
            setattr(self, k, getattr(self, k) + v)


class Disk:
    def __init__(self, root: str, disk_id: str, block_size: int, capacity: int,
                 base: int, counters: Counters):
        self.id = disk_id
        self.block_size = block_size
        self.capacity = capacity
        self.base = base
        self.counters = counters
        self.local = Counters()
        self.dir = os.path.join(root, "disks", disk_id)
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, "blocks.bin")
        if not os.path.exists(self.path) or os.path.getsize(self.path) != capacity * block_size:
            self._create()

    def _create(self) -> None:
        with open(self.path, "wb") as fh:
            fh.truncate(self.capacity * self.block_size)

    def _offset(self, phys: int) -> int:
        local = phys - self.base
        if not (0 <= local < self.capacity):
            raise ValueError(f"block {phys} outside disk {self.id} "
                             f"[{self.base},{self.base + self.capacity})")
        return local * self.block_size

    def write_block(self, phys: int, data: bytes) -> None:
        if len(data) != self.block_size:
            raise ValueError(f"payload must be {self.block_size} bytes, got {len(data)}")
        offset = self._offset(phys)
        fd = os.open(self.path, os.O_RDWR)
        try:
            os.lseek(fd, offset, os.SEEK_SET)
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                view = view[n:]
            os.fsync(fd)
        finally:
            os.close(fd)
        self.counters.write_bytes += len(data)
        self.counters.write_ops += 1
        self.local.write_bytes += len(data)
        self.local.write_ops += 1

    def read_block(self, phys: int, *, charge: bool = True) -> bytes:
        offset = self._offset(phys)
        fd = os.open(self.path, os.O_RDONLY)
        try:
            os.lseek(fd, offset, os.SEEK_SET)
            chunks = []
            need = self.block_size
            while need:
                chunk = os.read(fd, need)
                if not chunk:
                    raise IOError(f"short read at disk {self.id} block {phys}")
                chunks.append(chunk)
                need -= len(chunk)
            data = b"".join(chunks)
        finally:
            os.close(fd)
        if charge:
            self.counters.read_bytes += len(data)
            self.counters.read_ops += 1
            self.local.read_bytes += len(data)
            self.local.read_ops += 1
        return data

    def allocated_bytes(self) -> int:
        """Physical storage used (sparse holes cost nothing)."""
        st = os.stat(self.path)
        return st.st_blocks * 512
