# ADR 0005: LRU eviction

## Context
A cache must stay bounded. Memory limits don't help if evicted keys come back after a restart.

## Decision
- `--max-keys N` (0 = unlimited, the default). When a SET would add a new key beyond N, the server first evicts the least recently used key.
- An eviction is logged as an ordinary `DEL` record, then applied to memory. No new record type.
- Eviction happens BEFORE the new SET is logged. If a log write fails, the client gets an error and no acknowledged state is wrong.
- Only GET and SET refresh a key's recency. Keys are kept in an `OrderedDict`, oldest first.
- When full, the expiry sweep runs first so already-expired keys are dropped before live ones.
- On startup, after replay, the store is trimmed to the limit (logging each eviction), so restarting with a smaller limit works.

## Alternatives considered
- **Evict silently without logging.** Replay would bring the key back.
- **Evict after the SET.** A failed log write on the eviction would leave the SET applied while the client was told it failed.
- **Limit by memory size, like Redis `maxmemory`.** More realistic, but Python object sizes are hard to measure accurately. Counting keys is simple and testable.
- **Approximated LRU (Redis samples a few keys).** Cheaper at scale; exact LRU is trivial here.
- **Log recency.** Would turn every GET into a disk write.

## Consequences
- Recency is rebuilt from write order after a restart. Read history is lost.
- Evictions add DEL records, so the log grows faster and nothing compacts it yet.
- Count-based limits ignore value size: 1000 huge values can use much more memory than 1000 small ones.
- A client can't tell an evicted key from one that never existed, as in any cache.