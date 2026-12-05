import os, sys, shutil, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cowstore.store import Store

BS = 64


def new_store(root=None, disks=None, crash=None, block_size=BS, clock=None):
    root = root or tempfile.mkdtemp(prefix="cow-")
    kw = dict(block_size=block_size, disks=disks or [("d0", 128)])
    if crash is not None:
        kw["crash"] = crash
    if clock is not None:
        kw["clock"] = clock
    return Store(root, **kw)


def reopen(spec_root, disks=None, block_size=BS, crash=None):
    kw = dict(block_size=block_size, disks=disks or [("d0", 128)])
    if crash is not None:
        kw["crash"] = crash
    return Store(spec_root, **kw)


def content(byte):
    return bytes([byte]) * BS


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def advance(self, dt=1.0):
        self.t += dt


def cleanup(*roots):
    for r in roots:
        shutil.rmtree(r, ignore_errors=True)


def assert_consistent(store):
    errors = store.catalog.check_invariants()
    assert not errors, "invariant violations: " + "; ".join(errors)
