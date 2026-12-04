"""In-memory store with key expiry."""
import heapq
import time


def now_ms():
    return time.time_ns() // 1_000_000


class Store:
    def __init__(self, clock=now_ms):
        self.clock = clock
        self.data = {}      # key -> value
        self.expires = {}   # key -> absolute expiry time (ms)
        self._heap = []     # (expiry_ms, key), may contain stale entries

    # ---- raw operations: no clock checks. Used by log replay. ----
    def set(self, key, value):
        self.data[key] = value
        self.expires.pop(key, None)

    def delete(self, key):
        existed = key in self.data
        self.data.pop(key, None)
        self.expires.pop(key, None)
        return existed

    def set_expiry(self, key, ts_ms):
        if key not in self.data:
            return False
        self.expires[key] = ts_ms
        heapq.heappush(self._heap, (ts_ms, key))
        return True

    # ---- live operations: expiry-aware ----
    def _drop_if_expired(self, key):
        ts = self.expires.get(key)
        if ts is not None and ts <= self.clock():
            self.delete(key)

    def get(self, key):
        self._drop_if_expired(key)
        return self.data.get(key)

    def exists(self, key):
        self._drop_if_expired(key)
        return key in self.data

    def sweep(self, limit=1000):
        """Remove expired keys, looking at up to `limit` heap entries."""
        now = self.clock()
        removed = 0
        for _ in range(limit):
            if not self._heap or self._heap[0][0] > now:
                break
            ts, key = heapq.heappop(self._heap)
            if self.expires.get(key) == ts:  # skip stale heap entries
                self.delete(key)
                removed += 1
        return removed

    def purge_all_expired(self):
        return self.sweep(limit=len(self._heap) + 1)