"""Randomized test: the real database must always agree with a dead-simple model."""
import random
import zlib

import pytest

from mini_kv.db import Database
from mini_kv.resp import NULL, OK, PONG, bulk, error, integer
from mini_kv.wal import HEADER, WAL, encode_payload

T0 = 1_000_000

KEYS = [b"a", b"b", b"c", b"d", b"e", b"f"]  # few keys, so commands collide often
VALUES = [b"", b"x", b"hello", b"a\r\nb", b"\x00\xff"]
SECONDS = [b"-1", b"0", b"1", b"3", b"10", b"abc", b"1.5"]  # includes invalid ones
TIME_JUMPS = [0, 1, 500, 1000, 2000, 5000, 10_000]

# Weighted menu of what can happen at each step.
OPS = (
    ["SET"] * 30 + ["GET"] * 30 + ["DEL"] * 10 + ["EXPIRE"] * 15 + ["PING"]
    + ["TICK"] * 8 + ["SWEEP"] * 3 + ["RESTART"] * 2
)
COMMAND_OPS = {"SET", "GET", "DEL", "EXPIRE", "PING"}


@pytest.fixture(autouse=True)
def no_real_fsync(monkeypatch):
    """Skip real disk flushes in this file: this test checks logic, not power loss."""
    monkeypatch.setattr(WAL, "_fsync", lambda self: None)


class FakeClock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


class Model:
    """The simplest correct implementation: one dict. No log, no heap, no restarts."""

    def __init__(self, clock):
        self.clock = clock
        self.items = {}  # key -> (value, deadline_ms or None)

    def alive(self, key):
        item = self.items.get(key)
        if item is None:
            return False
        deadline = item[1]
        return deadline is None or deadline > self.clock()

    def execute(self, args):
        name, rest = args[0], args[1:]
        if name == b"PING":
            return PONG
        if name == b"SET":
            self.items[rest[0]] = (rest[1], None)
            return OK
        if name == b"GET":
            key = rest[0]
            return bulk(self.items[key][0]) if self.alive(key) else NULL
        if name == b"DEL":
            was_alive = self.alive(rest[0])
            self.items.pop(rest[0], None)
            return integer(1 if was_alive else 0)
        if name == b"EXPIRE":
            key = rest[0]
            try:
                seconds = int(rest[1])
            except ValueError:
                return error("value is not an integer or out of range")
            if not self.alive(key):
                return integer(0)
            if seconds <= 0:
                del self.items[key]
            else:
                self.items[key] = (self.items[key][0], self.clock() + seconds * 1000)
            return integer(1)
        raise AssertionError(f"model doesn't know {name!r}")


def make_command(rng, op):
    key = rng.choice(KEYS)
    if op == "SET":
        return [b"SET", key, rng.choice(VALUES)]
    if op == "GET":
        return [b"GET", key]
    if op == "DEL":
        return [b"DEL", key]
    if op == "EXPIRE":
        return [b"EXPIRE", key, rng.choice(SECONDS)]
    return [b"PING"]


def torn_record(rng):
    """A valid SET record cut short, like a crash in the middle of writing it."""
    payload = encode_payload([b"SET", b"a", b"never acknowledged"])
    record = HEADER.pack(len(payload), zlib.crc32(payload)) + payload
    return record[: rng.randrange(1, len(record))]  # always strictly incomplete


def restart(db, path, clock, model, rng, msg):
    """Shut the database down, maybe damage the log tail, start it again, compare."""
    db.wal.close()
    torn = rng.random() < 0.5
    if torn:
        with open(path, "ab") as f:
            f.write(torn_record(rng))

    new_db, _, discarded = Database.open(path, clock=clock)
    assert (discarded > 0) == torn, msg

    # Memory must hold exactly the keys that are still alive. Expired keys should
    # be removed at startup, not just hidden behind the lazy check on reads.
    alive = {k for k in KEYS if model.alive(k)}
    assert set(new_db.store.data) == alive, msg

    for k in KEYS:
        assert new_db.execute([b"GET", k]) == model.execute([b"GET", k]), msg
    return new_db


@pytest.mark.parametrize("seed", range(30))
def test_matches_reference_model(tmp_path, seed):
    rng = random.Random(seed)
    path = str(tmp_path / "t.wal")
    clock = FakeClock()
    model = Model(clock)
    db, _, _ = Database.open(path, clock=clock)
    history = []

    for step in range(400):
        op = rng.choice(OPS)
        msg = f"seed={seed} step={step} recent history: {history[-10:]}"

        if op in COMMAND_OPS:
            args = make_command(rng, op)
            history.append(args)
            assert db.execute(args) == model.execute(args), msg
        elif op == "TICK":
            jump = rng.choice(TIME_JUMPS)
            clock.t += jump
            history.append(f"time +{jump}ms")
        elif op == "SWEEP":
            db.store.sweep()  # background cleanup must never change what clients see
            history.append("sweep")
        else:
            history.append("restart")
            db = restart(db, path, clock, model, rng, msg)

    db = restart(db, path, clock, model, rng, f"seed={seed} final restart")
    db.wal.close()