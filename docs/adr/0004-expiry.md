# ADR 0004: Key expiry

## Context
Keys can have a time to live, and a restart must not give them a fresh one. Expired keys also must not stay in memory forever.

## Decision
- **Absolute time in the log.** `EXPIRE key 10` is logged as `PEXPIREAT key <unix time in ms>`. `EXPIRE` with zero or negative seconds is logged as `DEL`. Replay therefore restores the original deadline, however long the server was down.
- **Lazy deletion.** Every read checks the deadline and removes the key if it has passed.
- **Background sweep.** Every 0.1 s, a min-heap ordered by deadline is used to remove expired keys, up to 1000 per tick. This frees keys nobody reads again.
- **Startup purge.** After replay, every already-expired key is removed from memory.
- `SET` clears any existing expiry, as in Redis.

## Alternatives considered
- **Relative seconds in the log.** Wrong after a restart: a key with 4 seconds left would get a fresh 10.
- **Lazy deletion only.** Keys that are never read would stay in memory.
- **A timer per key.** Costs a lot of memory and scheduling overhead for many keys.
- **Redis's approach of randomly sampling keys that have a TTL.** Simpler data structure, but expiry is less precise.

## Consequences
- The heap can hold stale entries when a key's deadline is changed or the key is deleted. The sweep skips any entry whose deadline no longer matches the key's current deadline.
- Expiry depends on the wall clock. If the system clock jumps, deadlines shift with it. Redis has the same property.
- A key that expires is not logged as a deletion. Every replay re-derives expiry from the stored deadline.