"""Command handling: validate, log, apply, reply."""
import traceback

from .resp import OK, PONG, bulk, error, integer, parse_int
from .store import Store
from .wal import WAL, encode_payload


def apply_record(store, args):
    """Apply one logged change to memory. Same code for live writes and replay."""
    op = args[0]
    if op == b"SET":
        store.set(args[1], args[2])
    elif op == b"DEL":
        store.delete(args[1])
    elif op == b"PEXPIREAT":
        store.set_expiry(args[1], int(args[2]))
    else:
        raise ValueError(f"unknown log record type {op!r}")


class Database:
    def __init__(self, store, wal, max_keys=0):
        self.store = store
        self.wal = wal
        self.max_keys = max_keys  # 0 means unlimited
        self.evictions = 0
        self.listeners = []     # replicas: called with every committed record
        self.read_only = False  # True on a follower

    @classmethod
    def open(cls, path, policy="always", clock=None, max_keys=0):
        store = Store(clock) if clock else Store()
        wal = WAL(path, policy)
        count, discarded = wal.recover(lambda args: apply_record(store, args))
        store.purge_all_expired()
        db = cls(store, wal, max_keys)
        db._evict_down_to(max_keys)  # handles restarting with a smaller limit
        return db, count, discarded

    def _evict_down_to(self, limit):
        """Evict least-recently-used keys until at most `limit` keys remain.
        Each eviction is logged as a DEL first, so it survives a restart."""
        if not self.max_keys or len(self.store.data) <= limit:
            return
        self.store.sweep()  # drop already-expired keys before touching live ones
        while len(self.store.data) > limit:
            victim = self.store.oldest_key()
            self._commit([b"DEL", victim])
            self.evictions += 1

    def execute(self, args):
        try:
            return self._dispatch(args)
        except OSError as e:
            return error(f"could not write to log, command not applied: {e}")
        except Exception:
            traceback.print_exc()
            return error("internal error")

    def _commit(self, record):
        # THE RULE: log first (and fsync), memory second, replicas and reply after.
        self.wal.append(encode_payload(record))
        apply_record(self.store, record)
        for send in self.listeners:
            send(record)

    @staticmethod
    def _arity_error(name):
        return error(f"wrong number of arguments for '{name.decode('utf-8', 'replace').lower()}' command")

    def _dispatch(self, args):
        name = args[0].upper()
        n = len(args)

        if self.read_only and name in (b"SET", b"DEL", b"EXPIRE"):
            return error("read-only replica: send writes to the leader")

        if name == b"PING":
            return PONG if n == 1 else self._arity_error(name)

        if name == b"GET":
            if n != 2:
                return self._arity_error(name)
            return bulk(self.store.get(args[1]))

        if name == b"SET":
            if n != 3:
                return self._arity_error(name)
            if args[1] not in self.store.data:  # a new key might need room
                self._evict_down_to(self.max_keys - 1)
            self._commit([b"SET", args[1], args[2]])
            return OK

        if name == b"DEL":
            if n != 2:
                return self._arity_error(name)
            if not self.store.exists(args[1]):
                return integer(0)
            self._commit([b"DEL", args[1]])
            return integer(1)

        if name == b"EXPIRE":
            if n != 3:
                return self._arity_error(name)
            seconds = parse_int(args[2])
            if seconds is None or abs(seconds) > 2**40:
                return error("value is not an integer or out of range")
            key = args[1]
            if not self.store.exists(key):
                return integer(0)
            if seconds <= 0:
                self._commit([b"DEL", key])
            else:
                deadline = self.store.clock() + seconds * 1000  # absolute time
                self._commit([b"PEXPIREAT", key, b"%d" % deadline])
            return integer(1)

        shown = name.decode("utf-8", "replace")
        return error(f"unknown command '{shown}'")