# ADR 0002: Flush policy

## Context
`write()` hands bytes to the operating system, but they can still be lost if the whole machine loses power. Only `fsync` forces them to disk, and it is slow.

## Decision
Every write follows: append to the log, then update memory, then reply. Two policies:
- `always` (default): fsync before every reply.
- `everysec`: fsync once per second from a helper thread, so the event loop isn't blocked. A power loss can lose up to about a second of acknowledged writes.

On macOS the log uses `F_FULLFSYNC`, because plain `fsync` there doesn't flush the drive's own cache. On other systems it uses `os.fsync`.

## Alternatives considered
- **Never fsync.** Fastest, but gives up durability against power loss.
- **Group commit** (one fsync shared by many writes). Better throughput while staying safe, but more complex. Not built.

## Consequences
- Both policies survive `kill -9`, because once `write()` returns the OS owns the bytes. The crash test therefore can't tell the policies apart. The difference only shows up on power loss or an OS crash, which I reasoned about but did not simulate.
- In `always` mode a slow fsync pauses every client, because commands run on one thread.
- Throughput numbers for each policy are measured separately (see the Benchmarks section of the README).