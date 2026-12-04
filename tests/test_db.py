import pytest

from mini_kv.db import Database
from mini_kv.resp import NULL, OK, PONG, bulk, integer
from mini_kv.wal import WAL

T0 = 1_000_000  # arbitrary starting time in ms


class FakeClock:
    """A clock we control. Changing .t is the same as time passing."""

    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


def run(db, *parts):
    return db.execute(list(parts))


def reopen(path, clock):
    """Start a 'server': recover from the log file at path."""
    db, _, _ = Database.open(path, clock=clock)
    return db


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def db(tmp_path, clock):
    database = reopen(str(tmp_path / "t.wal"), clock)
    yield database
    database.wal.close()


# ---------- basic commands ----------

def test_set_get(db):
    assert run(db, b"SET", b"name", b"alice") == OK
    assert run(db, b"GET", b"name") == bulk(b"alice")


def test_get_missing_is_null(db):
    assert run(db, b"GET", b"nope") == NULL


def test_set_overwrites(db):
    run(db, b"SET", b"k", b"1")
    run(db, b"SET", b"k", b"2")
    assert run(db, b"GET", b"k") == bulk(b"2")


def test_command_names_are_case_insensitive(db):
    assert run(db, b"set", b"k", b"v") == OK
    assert run(db, b"gEt", b"k") == bulk(b"v")


def test_ping(db):
    assert run(db, b"PING") == PONG
    assert run(db, b"PING", b"extra").startswith(b"-ERR wrong number")


def test_del(db):
    run(db, b"SET", b"k", b"v")
    assert run(db, b"DEL", b"k") == integer(1)
    assert run(db, b"GET", b"k") == NULL
    assert run(db, b"DEL", b"k") == integer(0)  # already gone


def test_wrong_number_of_arguments(db):
    assert run(db, b"GET") == b"-ERR wrong number of arguments for 'get' command\r\n"
    assert run(db, b"SET", b"k").startswith(b"-ERR wrong number")
    assert run(db, b"DEL").startswith(b"-ERR wrong number")
    assert run(db, b"EXPIRE", b"k").startswith(b"-ERR wrong number")


def test_unknown_command(db):
    assert run(db, b"FOO") == b"-ERR unknown command 'FOO'\r\n"


# ---------- expiry timing ----------

def test_key_expires_exactly_at_deadline(db, clock):
    run(db, b"SET", b"k", b"v")
    assert run(db, b"EXPIRE", b"k", b"10") == integer(1)

    clock.t = T0 + 9999
    assert run(db, b"GET", b"k") == bulk(b"v")  # 1 ms to go: still alive

    clock.t = T0 + 10000
    assert run(db, b"GET", b"k") == NULL        # deadline reached: gone


def test_expire_on_missing_key(db):
    assert run(db, b"EXPIRE", b"nope", b"10") == integer(0)


def test_expire_rejects_non_integer(db):
    run(db, b"SET", b"k", b"v")
    expected = b"-ERR value is not an integer or out of range\r\n"
    assert run(db, b"EXPIRE", b"k", b"abc") == expected
    assert run(db, b"EXPIRE", b"k", b"1.5") == expected
    assert run(db, b"GET", b"k") == bulk(b"v")  # key untouched


@pytest.mark.parametrize("seconds", [b"0", b"-5"])
def test_expire_zero_or_negative_deletes_now(db, seconds):
    run(db, b"SET", b"k", b"v")
    assert run(db, b"EXPIRE", b"k", seconds) == integer(1)
    assert run(db, b"GET", b"k") == NULL


def test_set_clears_expiry(db, clock):
    run(db, b"SET", b"k", b"old")
    run(db, b"EXPIRE", b"k", b"10")
    run(db, b"SET", b"k", b"new")  # overwriting removes the TTL

    clock.t = T0 + 60_000
    assert run(db, b"GET", b"k") == bulk(b"new")


def test_expire_again_replaces_old_deadline(db, clock):
    run(db, b"SET", b"k", b"v")
    run(db, b"EXPIRE", b"k", b"10")
    run(db, b"EXPIRE", b"k", b"100")

    clock.t = T0 + 50_000  # past the first deadline, before the second
    assert run(db, b"GET", b"k") == bulk(b"v")


def test_expire_on_already_expired_key_returns_0(db, clock):
    run(db, b"SET", b"k", b"v")
    run(db, b"EXPIRE", b"k", b"10")
    clock.t = T0 + 20_000
    assert run(db, b"EXPIRE", b"k", b"10") == integer(0)


# ---------- the two ways expired keys get removed ----------

def test_lazy_deletion_removes_key_on_read(db, clock):
    run(db, b"SET", b"k", b"v")
    run(db, b"EXPIRE", b"k", b"10")
    clock.t = T0 + 10_000
    assert b"k" in db.store.data        # expired, but nobody has looked yet
    run(db, b"GET", b"k")
    assert b"k" not in db.store.data    # the read cleaned it up


def test_background_sweep_removes_unread_keys(db, clock):
    for i in range(5):
        run(db, b"SET", b"k%d" % i, b"v")
        run(db, b"EXPIRE", b"k%d" % i, b"10")
    run(db, b"SET", b"keeper", b"v")
    run(db, b"EXPIRE", b"keeper", b"1000")

    clock.t = T0 + 10_000
    assert db.store.sweep() == 5        # nobody read them; sweep still finds them
    assert set(db.store.data) == {b"keeper"}


def test_sweep_ignores_stale_heap_entries(db, clock):
    run(db, b"SET", b"k", b"v")
    run(db, b"EXPIRE", b"k", b"10")     # heap entry at T0+10s
    run(db, b"EXPIRE", b"k", b"100")    # new deadline; old heap entry is now stale

    clock.t = T0 + 10_000
    assert db.store.sweep() == 0        # must not delete a key that's still valid
    assert run(db, b"GET", b"k") == bulk(b"v")


# ---------- restarts ----------

def test_data_survives_restart(tmp_path):
    path = str(tmp_path / "t.wal")
    clock = FakeClock()
    db = reopen(path, clock)
    run(db, b"SET", b"a", b"1")
    run(db, b"SET", b"b", b"2")
    run(db, b"DEL", b"a")
    db.wal.close()

    db = reopen(path, clock)
    assert run(db, b"GET", b"a") == NULL
    assert run(db, b"GET", b"b") == bulk(b"2")
    db.wal.close()


def test_ttl_survives_restart_without_resetting(tmp_path):
    path = str(tmp_path / "t.wal")
    clock = FakeClock()
    db = reopen(path, clock)
    run(db, b"SET", b"k", b"v")
    run(db, b"EXPIRE", b"k", b"10")
    db.wal.close()

    clock.t = T0 + 6000  # server was down for 6 seconds
    db = reopen(path, clock)
    assert run(db, b"GET", b"k") == bulk(b"v")

    clock.t = T0 + 9999
    assert run(db, b"GET", b"k") == bulk(b"v")

    # With a relative "10 seconds" in the log, the key would live until T0+16000.
    clock.t = T0 + 10_000
    assert run(db, b"GET", b"k") == NULL
    db.wal.close()


def test_key_that_expired_while_server_was_down_is_gone(tmp_path):
    path = str(tmp_path / "t.wal")
    clock = FakeClock()
    db = reopen(path, clock)
    run(db, b"SET", b"k", b"v")
    run(db, b"EXPIRE", b"k", b"10")
    db.wal.close()

    clock.t = T0 + 60_000
    db = reopen(path, clock)
    assert b"k" not in db.store.data    # removed during startup, not just hidden
    assert run(db, b"GET", b"k") == NULL
    db.wal.close()


def test_set_after_expire_survives_restart_with_no_ttl(tmp_path):
    # Replay applies SET, PEXPIREAT, SET in order; the last SET must clear the TTL.
    path = str(tmp_path / "t.wal")
    clock = FakeClock()
    db = reopen(path, clock)
    run(db, b"SET", b"k", b"old")
    run(db, b"EXPIRE", b"k", b"10")
    run(db, b"SET", b"k", b"new")
    db.wal.close()

    clock.t = T0 + 60_000
    db = reopen(path, clock)
    assert run(db, b"GET", b"k") == bulk(b"new")
    db.wal.close()


# ---------- what actually lands in the log ----------

def read_log(path):
    got = []
    wal = WAL(path)
    wal.recover(got.append)
    wal.close()
    return got


def test_log_stores_absolute_expiry_time(db, clock, tmp_path):
    run(db, b"SET", b"k", b"v")
    run(db, b"EXPIRE", b"k", b"10")
    assert read_log(str(tmp_path / "t.wal")) == [
        [b"SET", b"k", b"v"],
        [b"PEXPIREAT", b"k", b"%d" % (T0 + 10_000)],  # a clock time, not "10"
    ]


def test_log_records_only_changes(db, tmp_path):
    run(db, b"GET", b"k")
    run(db, b"PING")
    run(db, b"DEL", b"missing")           # deleting nothing changes nothing
    run(db, b"EXPIRE", b"missing", b"5")
    run(db, b"EXPIRE", b"missing", b"abc")
    assert read_log(str(tmp_path / "t.wal")) == []


def test_zero_expire_is_logged_as_del(db, tmp_path):
    run(db, b"SET", b"k", b"v")
    run(db, b"EXPIRE", b"k", b"0")
    assert read_log(str(tmp_path / "t.wal")) == [
        [b"SET", b"k", b"v"],
        [b"DEL", b"k"],
    ]


# ---------- log first, memory second ----------

def test_failed_log_write_changes_nothing(db, monkeypatch):
    def disk_full(payload):
        raise OSError("disk full")

    monkeypatch.setattr(db.wal, "append", disk_full)

    reply = run(db, b"SET", b"k", b"v")
    assert reply.startswith(b"-ERR could not write")  # client is told it failed
    assert run(db, b"GET", b"k") == NULL              # and memory was not changed