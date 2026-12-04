# ADR 0006: Replication

## Context
Show how a single-node store can be copied to another node, and what that costs.

## Decision
Async leader-follower. A follower sends `SYNC`; the leader replies with a snapshot (`RESET`, then `SET`/`PEXPIREAT` for each key), then streams every record after it is logged and applied. The follower applies records through its own log-first path, so it is durable. Followers reject writes. Failover is manual.

## Alternatives considered
- **Synchronous replication** (leader waits for the follower before replying): no lost writes on leader failure, but every write waits for the network and a dead follower blocks the leader.
- **Resuming from an offset instead of a full resync:** faster reconnects, but needs log positions and a backlog buffer. Not built.
- **Automatic failover (leader election):** needs a consensus protocol. Not built.

## Consequences
- The leader can acknowledge a write the follower never received. If the leader dies, that write is lost from the follower's point of view.
- Followers can serve stale reads.
- Every reconnect copies the entire dataset.
- A slow follower makes the leader buffer in memory (no backpressure).
- Followers apply the leader's absolute expiry timestamps, so clock differences between machines shift TTLs.
- The snapshot and the stream are sent without yielding to the event loop, so no write can fall between them. That relies on the single-threaded model from ADR 0003.