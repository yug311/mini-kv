"""Tests for LRU eviction (--max-keys)."""

import pytest

from mini_kv.db import Database
from mini_kv.resp import NULL, OK
from mini_kv.wal import WAL

T0 = 1_000_000


class FakeClock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


def run(db, *parts):
    return db.execute(list(parts))


def keys(db):
    """Keys in memory, least recently used first. Reads store.data directly,
    because a GET would refresh recency and change what we're measuring."""
    return list(db.store.data)


def read_log(path):
    got = []
    wal = WAL(path)
    wal.recover(got.append)
    wal.close()
    return got


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def path(tmp_path):
    return str(tmp_path / "t.wal")


@pytest.fixture
def open_db(path, clock):
    """open_db(max_keys) starts a 'server' on the same log file each time."""
    opened = []

    def _open(max_keys):
        db, _, _ = Database.open(path, clock=clock, max_keys=max_keys)
        opened.append(db)
        return db

    yield _open
    for db in opened:
        db.wal.close()  # safe to call twice


# ---------- basic eviction ----------

def test_unlimited_by_default(open_db):
    db = open_db(0)
    for i in range(50):
        run(db, b"SET", b"k%d" % i, b"v")
    assert len(db.store.data) == 50
    assert db.evictions == 0


def test_evicts_oldest_key_when_full(open_db):
    db = open_db(3)
    for k in (b"a", b"b", b"c"):
        assert run(db, b"SET", k, b"1") == OK
    assert keys(db) == [b"a", b"b", b"c"]

    assert run(db, b"SET", b"d", b"1") == OK
    assert keys(db) == [b"b", b"c", b"d"]  # a was the oldest
    assert db.evictions == 1


def test_limit_of_one(open_db):
    db = open_db(1)
    run(db, b"SET", b"a", b"1")
    run(db, b"SET", b"b", b"1")
    assert keys(db) == [b"b"]
    assert db.evictions == 1


# ---------- what counts as "use" ----------

def test_get_refreshes_recency(open_db):
    db = open_db(3)
    for k in (b"a", b"b", b"c"):
        run(db, b"SET", k, b"1")
    run(db, b"GET", b"a")                  # a is now the most recent; b is the oldest
    run(db, b"SET", b"d", b"1")
    assert keys(db) == [b"c", b"a", b"d"]  # b was evicted, not a


def test_overwrite_refreshes_recency_and_needs_no_room(open_db):
    db = open_db(3)
    for k in (b"a", b"b", b"c"):
        run(db, b"SET", k, b"1")
    run(db, b"SET", b"a", b"2")            # existing key: nothing to evict
    assert db.evictions == 0
    assert keys(db) == [b"b", b"c", b"a"]

    run(db, b"SET", b"d", b"1")
    assert keys(db) == [b"c", b"a", b"d"]  # b was evicted


def test_del_and_expire_do_not_refresh_recency(open_db):
    db = open_db(3)
    for k in (b"a", b"b", b"c"):
        run(db, b"SET", k, b"1")
    run(db, b"EXPIRE", b"a", b"100")       # touches a, but is not a "use"
    run(db, b"DEL", b"missing")
    assert keys(db) == [b"a", b"b", b"c"]  # a is still the oldest

    run(db, b"SET", b"d", b"1")
    assert keys(db) == [b"b", b"c", b"d"]  # a was evicted


# ---------- evictions are logged ----------

def test_eviction_is_logged_as_del_before_the_new_set(open_db, path):
    db = open_db(2)
    run(db, b"SET", b"a", b"1")
    run(db, b"SET", b"b", b"2")
    run(db, b"SET", b"c", b"3")
    assert read_log(path) == [
        [b"SET", b"a", b"1"],
        [b"SET", b"b", b"2"],
        [b"DEL", b"a"],         # eviction: logged first...
        [b"SET", b"c", b"3"],   # ...then the write that needed the room
    ]


def test_evicted_key_stays_gone_after_restart(open_db):
    # The GET makes recency differ from write order. Without it, the startup
    # trim would quietly re-evict the same key and hide a missing log record.
    db = open_db(2)
    run(db, b"SET", b"a", b"1")
    run(db, b"SET", b"b", b"1")
    run(db, b"GET", b"a")
    run(db, b"SET", b"c", b"1")            # evicts b, not a
    assert keys(db) == [b"a", b"c"]
    db.wal.close()

    db = open_db(2)                        # simulated restart
    assert keys(db) == [b"a", b"c"]
    assert run(db, b"GET", b"b") == NULL


def test_recency_after_restart_follows_write_order_not_reads(open_db):
    db = open_db(3)
    for k in (b"a", b"b", b"c"):
        run(db, b"SET", k, b"1")
    run(db, b"GET", b"a")                  # live order: b, c, a
    db.wal.close()

    db = open_db(3)
    assert keys(db) == [b"a", b"b", b"c"]  # reads aren't logged, so that's forgotten

    run(db, b"SET", b"d", b"1")
    assert keys(db) == [b"b", b"c", b"d"]  # a is evicted now, even though it was read last


def test_restarting_with_a_smaller_limit_trims_and_logs_it(open_db):
    db = open_db(5)
    for k in (b"a", b"b", b"c", b"d", b"e"):
        run(db, b"SET", k, b"1")
    db.wal.close()

    db = open_db(2)
    assert keys(db) == [b"d", b"e"]
    assert db.evictions == 3
    db.wal.close()

    db = open_db(0)                        # no limit: nothing can trim anymore
    assert keys(db) == [b"d", b"e"]        # so the trimming must have been logged


# ---------- expiry interaction ----------

def test_expired_keys_are_dropped_before_live_ones(open_db, clock, path):
    db = open_db(3)
    for k in (b"a", b"b", b"c"):
        run(db, b"SET", k, b"1")
    run(db, b"EXPIRE", b"b", b"10")
    clock.t = T0 + 10_000                  # b is dead, but nobody has read it

    run(db, b"SET", b"d", b"1")
    assert keys(db) == [b"a", b"c", b"d"]  # b made the room; live key a survived
    assert db.evictions == 0
    assert b"DEL" not in [r[0] for r in read_log(path)]


# ---------- failing disk ----------

def test_failed_log_write_during_eviction_changes_nothing(open_db, monkeypatch):
    db = open_db(2)
    run(db, b"SET", b"a", b"1")
    run(db, b"SET", b"b", b"1")

    def disk_full(payload):
        raise OSError("disk full")

    monkeypatch.setattr(db.wal, "append", disk_full)
    reply = run(db, b"SET", b"c", b"1")
    assert reply.startswith(b"-ERR could not write")
    assert keys(db) == [b"a", b"b"]        # nothing evicted, nothing added
    assert db.evictions == 0


def test_failed_write_after_eviction_only_costs_a_harmless_eviction(open_db, monkeypatch):
    db = open_db(2)
    run(db, b"SET", b"a", b"1")
    run(db, b"SET", b"b", b"1")

    real_append = db.wal.append
    calls = []

    def second_write_fails(payload):
        calls.append(1)
        if len(calls) == 2:
            raise OSError("disk full")
        return real_append(payload)

    monkeypatch.setattr(db.wal, "append", second_write_fails)
    reply = run(db, b"SET", b"c", b"1")    # call 1 logs "DEL a", call 2 (SET c) fails
    assert reply.startswith(b"-ERR could not write")
    assert keys(db) == [b"b"]              # a was evicted, c was never stored
    db.wal.close()

    db = open_db(2)
    assert keys(db) == [b"b"]              # restart agrees with memory