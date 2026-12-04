# mini-kv

![CI](https://github.com/yug311/mini-kv/actions/workflows/ci.yml/badge.svg)

A small Redis-style key-value database written from scratch in Python: raw TCP, a hand-written wire-protocol parser, a write-ahead log with checksums, and crash recovery. It speaks a subset of the Redis protocol (RESP), so the standard `redis-cli` works against it.

The goal was to understand how databases work underneath, in particular what happens when the process dies at the worst possible moment.

## Try it (30 seconds)

You need Python 3.12+ and `redis-cli` (`brew install redis` on macOS).

```bash
# Terminal 1: start the server
python -m mini_kv.server

# Terminal 2: write some data
redis-cli -p 6380 SET name alice
redis-cli -p 6380 EXPIRE name 300
redis-cli -p 6380 GET name

# Kill the server with no warning, then start it again (Terminal 1)
pkill -9 -f mini_kv.server
python -m mini_kv.server        # prints: recovered 2 records, discarded 0 bad bytes

# The data is still there
redis-cli -p 6380 GET name      # "alice"
```

Or with Docker (the log lives in a volume, so it survives the container):

```bash
docker build -t mini-kv .
docker run -d --name kv -p 6380:6380 -v mini-kv-data:/data mini-kv
redis-cli -p 6380 SET name alice
docker kill kv && docker rm kv          # SIGKILL
docker run -d --name kv -p 6380:6380 -v mini-kv-data:/data mini-kv
redis-cli -p 6380 GET name              # "alice"
```

## Commands

| Command | Reply |
|---|---|
| `SET key value` | `OK`. Overwrites the value and clears any expiry. |
| `GET key` | The value, or nil if the key is missing or expired. |
| `DEL key` | `1` if the key existed, else `0`. One key per call. |
| `EXPIRE key seconds` | `1` if the key exists, else `0`. Zero or negative deletes the key now. |
| `PING` | `PONG` |

Full details are in [DESIGN.md](DESIGN.md).
Design decisions and the alternatives I rejected are in [docs/adr/](docs/adr/).

## How it works

```mermaid
flowchart LR
    C["Client (redis-cli)"] -->|"RESP bytes over TCP"| S["server.py: asyncio event loop"]
    S --> P["resp.py: buffer and parse commands"]
    P --> D["db.py: validate and dispatch"]
    D -->|"1. append record, fsync"| W[("wal.py: write-ahead log file")]
    D -->|"2. apply change"| M["store.py: dict + expiry heap"]
    D -->|"3. reply"| C
    SW["background sweep, every 0.1s"] --> M
    W -.->|"on startup: replay good records, truncate bad tail"| M
```

**Every write follows one rule: log first, memory second, reply last.** The server never says `OK` for data that isn't in the log.

- **Write-ahead log.** Each record is `length | crc32 | payload`. After a crash, recovery replays records from the top and stops at the first one that is incomplete or fails its checksum. It then truncates the file there, so later writes can't land behind garbage.
- **Expiry survives restarts.** The log stores an absolute deadline (`PEXPIREAT key <unix ms>`), never "10 seconds from now". Expired keys are removed lazily on read and by a background sweep.
- **One thread, no locks.** A single asyncio event loop runs each command to completion, so commands can't interleave. Real Redis uses the same model.
- **Flush policy.** `--fsync always` (default) flushes to disk before every reply. `--fsync everysec` flushes once a second: faster, but a power loss can lose up to about a second of acknowledged writes. On macOS the log uses `F_FULLFSYNC`, because plain `fsync` there doesn't force the disk cache to flush.

## Testing

```bash
pip install -r requirements-dev.txt
pytest                                           # everything below, except the long crash run
python -m scripts.crash_test --cycles 100        # long kill -9 run
```

| Test | What it checks |
|---|---|
| Parser tests | Commands split across reads, many commands in one read, and malformed input raising errors instead of crashing. |
| WAL tests | A crash simulated at **every byte position** of the log, flipped bytes caught by the checksum, and writes after recovery surviving the next restart. |
| Command and expiry tests | A fake clock tests TTL timing exactly, TTLs surviving a restart, and a failed log write leaving memory untouched. |
| Randomized test | Random commands, time jumps, restarts, and torn log tails, compared against a plain-dict reference model across 30 seeds of 400 steps each. |
| `kill -9` crash test | Starts the real server, hammers it with concurrent TCP clients, and `SIGKILL`s it at random moments. After each restart, every write the server acknowledged must still be present. |

I checked that the tests catch bugs by planting them on purpose: removing log truncation, swapping the log and memory steps, and buffering writes before acknowledging them. Each one made at least one test fail.

Latest long run on my machine: `python -m scripts.crash_test --cycles 100 --fsync always` → 15,473 acknowledged writes across 100 `kill -9` cycles, 0 lost. Process crashes only, not power loss.
CI (GitHub Actions) runs lint, all tests, and the Docker build on every push.

## Limitations

- **Not Redis-compatible.** It implements five commands and the RESP framing, nothing else (no pipelining-specific optimizations, no auth, no replication, no data types beyond strings).
- **Power loss is reasoned about, not tested.** `kill -9` proves no acknowledged write is lost when the process dies. It can't prove what happens if the whole machine loses power, which is where the `always` and `everysec` policies differ.
- **The log only grows.** There is no compaction yet, and recovery reads the whole log into memory at startup.
- **No graceful shutdown.** The server ignores SIGTERM, so `docker stop` waits 10 seconds and then kills it. No data is lost, because crash safety doesn't depend on a clean exit.
- **Python is slower than Redis.** It runs one thread, and in `always` mode every write waits for a disk flush.
- **Not production software.** It's a learning project.