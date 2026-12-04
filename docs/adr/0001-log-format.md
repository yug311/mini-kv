# ADR 0001: Log record format

## Context
Every write must survive a crash, and a crash can leave the last record half-written. Recovery has to tell a good record from a damaged one without any outside help.

## Decision
A binary, append-only log. Each record is `length (4 bytes) | crc32 (4 bytes) | payload`, with big-endian numbers. The payload is an argument count followed by length-prefixed arguments. Only three record types exist: `SET`, `DEL`, `PEXPIREAT`. Recovery replays records from the top and stops at the first one that is incomplete, fails its checksum, or doesn't decode. It then truncates the file there.

## Alternatives considered
- **Text log in RESP, like Redis's AOF.** Human-readable and reuses the parser, but a torn record is much harder to detect without a checksum.
- **One checksum for the whole file.** Any torn write would invalidate everything.
- **Skip a bad record and keep reading.** Not possible: once a record is damaged, its length field can't be trusted, so there's no way to find the next record.

## Consequences
- A crash mid-write loses only the unacknowledged record at the tail.
- Real corruption in the middle of the file discards everything after it. That's an accepted tradeoff, since a crash only damages the end of an append-only file.
- Truncating the bad tail is required. Without it, new records would land behind the garbage and be lost on the next restart.
- CRC32 catches accidental damage, not tampering.
- There is no file header or version number, so changing the format later would need a migration.
- The log only grows, and recovery reads the whole file into memory. Compaction would fix this.