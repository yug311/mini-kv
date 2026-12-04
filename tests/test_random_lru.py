"""Randomized test of LRU eviction: the real database vs. a simple model."""
import random
from collections import OrderedDict

import pytest

from mini_kv.db import Database
from mini_kv.resp import NULL, OK, PONG, bulk, error, integer
from mini_kv.wal import WAL

T0 = 1_000_000
KEYS = [b"a", b"b", b"c", b"d", b"e", b"f", b"g", b"h"]
VALUES = [b"x", b"hello", b"a\r\nb"]
SECONDS = [b"-1", b"0", b"1", b"3", b"10", b"abc"]
TIME_JUMPS = [0, 500, 1000, 2000, 5000, 10_000]
LIMITS = [1, 2, 3, 4]
OPS = (
    ["SET"] * 30 + ["GET"] * 30 + ["DEL"] * 8 + ["EXPIRE"] * 12 + ["PING"]
    + ["TICK"] * 8 + ["SWEEP"] * 3 + ["RESTART"] * 3
)


@pytest.fixture(autouse=True)
def no_real_fsync(monkeypatch):
    monkeypatch.setattr(WAL, "_fsync", lambda self: None)


class FakeClock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


class Model:
    """Plain-Python LRU cache. items is ordered least recently used first."""

    def __init__(self, clock, limit):
        self.clock = clock
        self.limit = limit
        self.items = OrderedDict()   # key -> value
        self.deadline = {}           # key -> expiry time (ms)
        self.written = {}            # key -> stamp of its last SET
        self.stamp = 0

    def expired(self, key):
        d = self.deadline.get(key)
        return d is not None and d <= self.clock()

    def remove(self, key):
        self.items.pop(key, None)
        self.deadline.pop(key, None)
        self.written.pop(key, None)

    def drop_if_expired(self, key):
        if self.expired(key):
            self.remove(key)

    def sweep(self):
        for key in list(self.items):
            if self.expired(key):
                self.remove(key)

    def evict_down_to(self, limit):
        if len(self.items) <= limit:
            return
        self.sweep()  # dead keys go before live ones
        while len(self.items) > limit:
            self.remove(next(iter(self.items)))

    def restart(self, new_limit):
        # Recency is rebuilt from write order; expired keys are purged.
        self.sweep()
        order = sorted(self.items, key=lambda k: self.written[k])
        self.items = OrderedDict((k, self.items[k]) for k in order)
        self.limit = new_limit
        self.evict_down_to(new_limit)

    def execute(self, args):
        name, rest = args[0], args[1:]
        if name == b"PING":
            return PONG
        key = rest[0]
        if name == b"GET":
            self.drop_if_expired(key)
            if key not in self.items:
                return NULL
            self.items.move_to_end(key)
            return bulk(self.items[key])
        if name == b"SET":
            if key not in self.items:
                self.evict_down_to(self.limit - 1)
            self.items[key] = rest[1]
            self.items.move_to_end(key)
            self.deadline.pop(key, None)
            self.stamp += 1
            self.written[key] = self.stamp
            return OK
        if name == b"DEL":
            self.drop_if_expired(key)
            if key not in self.items:
                return integer(0)
            self.remove(key)
            return integer(1)
        if name == b"EXPIRE":
            try:
                seconds = int(rest[1])
            except ValueError:
                return error("value is not an integer or out of range")
            self.drop_if_expired(key)
            if key not in self.items:
                return integer(0)
            if seconds <= 0:
                self.remove(key)
            else:
                self.deadline[key] = self.clock() + seconds * 1000
            return integer(1)
        raise AssertionError(f"model doesn't know {name!r}")


def make_command(rng, op):
    key = rng.choice(KEYS)
    if op == "SET":
        return [b"SET", key, rng.choice(VALUES)]
    if op == "EXPIRE":
        return [b"EXPIRE", key, rng.choice(SECONDS)]
    if op == "PING":
        return [b"PING"]
    return [op.encode(), key]


@pytest.mark.parametrize("seed", range(30))
def test_lru_matches_model(tmp_path, seed):
    rng = random.Random(seed)
    path = str(tmp_path / "t.wal")
    clock = FakeClock()
    limit = rng.choice(LIMITS)
    model = Model(clock, limit)
    db, _, _ = Database.open(path, clock=clock, max_keys=limit)
    history = []

    for step in range(400):
        op = rng.choice(OPS)
        msg = f"seed={seed} step={step} recent history: {history[-10:]}"

        if op in ("SET", "GET", "DEL", "EXPIRE", "PING"):
            args = make_command(rng, op)
            history.append(args)
            assert db.execute(args) == model.execute(args), msg
        elif op == "TICK":
            jump = rng.choice(TIME_JUMPS)
            clock.t += jump
            history.append(f"time +{jump}ms")
        elif op == "SWEEP":
            db.store.sweep()
            model.sweep()
            history.append("sweep")
        else:
            db.wal.close()
            limit = rng.choice(LIMITS)
            history.append(f"restart with limit {limit}")
            db, _, _ = Database.open(path, clock=clock, max_keys=limit)
            model.restart(limit)

        # Same keys, same values, same LRU order, after every single step.
        assert list(db.store.data.items()) == list(model.items.items()), msg

    db.wal.close()