# ADR 0003: Threading model

## Context
Several clients can connect at once. Their commands must not interleave in ways that corrupt the dictionary or the log.

## Decision
One thread and one asyncio event loop, with no locks. Each command runs from start to finish without yielding, so two commands can never overlap. The only helper thread is the per-second fsync in `everysec` mode.

## Alternatives considered
- **A thread per client with a lock around the store.** Adds lock-ordering and contention problems. In CPython the GIL stops threads from running Python code in parallel anyway, so there is little to gain.
- **Multiple processes.** Would need the data sharded or shared, which is much more machinery than this project needs.

## Consequences
- Simple to reason about: there are no races on the store or the log to find.
- Real Redis also executes commands on a single thread.
- One slow command or one slow fsync delays every client.
- It uses one CPU core. Scaling out would mean sharding keys across processes or machines.
- Coordination approach across my projects: the payments project uses pessimistic row locks, the tracker uses optimistic concurrency, and this server avoids locks by serializing everything on one thread.