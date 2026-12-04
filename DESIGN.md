## 1. Commands

Replies use RESP types: simple string (`+OK`), bulk string (a value), null, integer (`:1`), error (`-ERR ...`).

- `SET key value`: stores the value, overwriting any existing one and clearing any expiry on that key. Replies `+OK`.
- `GET key`: returns the value as a bulk string, or null if the key doesn't exist or has expired.
- `DEL key`: removes one key. Replies `:1` if it existed, `:0` if not. (Real Redis accepts several keys; this server takes one.)
- `EXPIRE key seconds`: makes the key expire `seconds` from now. Replies `:1` if the key exists, `:0` if not. If `seconds` is zero or negative, the key is deleted immediately. If `seconds` is not an integer, replies `-ERR value is not an integer or out of range`.
- `PING`: replies `+PONG`. Clients like `redis-cli` and `redis-benchmark` use it to check the connection.
- Unknown command (for example `FOO`): replies `-ERR unknown command 'FOO'`. The connection stays open.
- Wrong number of arguments (for example `GET` with no key): replies `-ERR wrong number of arguments for 'get' command`. The connection stays open.

## 2. Log record format

Every write is appended to a file as one record:

```
| length (4 bytes) | crc32 (4 bytes) | payload (length bytes) |
```

- `length` is the payload size. `crc32` is a checksum of the payload, used to detect damage.
- The payload is: number of args (4 bytes), then each arg as its length (4 bytes) plus its bytes. All numbers are big-endian.
- Only three kinds of record exist: `SET key value`, `DEL key`, `PEXPIREAT key unix_ms`.
- `EXPIRE key 10` is logged as `PEXPIREAT key <absolute time in ms>`, never as "10 seconds". `EXPIRE` with zero or negative seconds is logged as `DEL`.

## 3. Startup recovery

1. Read the log from the top, one record at a time.
2. For each record, check that the header is complete, the payload is complete, the checksum matches, and the payload decodes.
3. If all checks pass, apply it to memory and continue.
4. At the first record that fails, stop. This is normally a half-written record from a crash.
5. Cut the file off right after the last good record. Without this, new writes would land after the garbage and be unreachable on the next restart.
6. Remove any keys whose expiry time has already passed.

Replay applies records blindly, with no clock checks. The log is a history of what happened, so we replay it exactly and clean up expired keys at the end.

## 4. Flush policy

Order for every write: **append to log, then update memory, then reply**. We never reply OK before the record is in the log.

- `always` (default): fsync after every record, before replying. Safest and slowest.
- `everysec`: fsync once per second in the background. Faster, but a power loss or OS crash can lose up to about 1 second of acknowledged writes.

A plain `kill -9` of the server doesn't lose data in either mode, because once `write()` returns the OS owns the bytes. fsync protects against the whole machine dying. On macOS we use `F_FULLFSYNC`, since plain fsync there doesn't force the disk cache to flush.

## 5. Expiry

- Expiry times are stored as absolute wall-clock milliseconds, so they mean the same thing after a restart.
- Lazy deletion: every read checks whether the key has expired and removes it if so.
- Background sweep: every 0.1s, remove expired keys using a min-heap ordered by expiry time. This frees memory for keys nobody reads again.
- `SET` clears any existing expiry on the key (same as Redis).

## 6. Threading model

One thread, one asyncio event loop, no locks. Each command runs start to finish without yielding, so two commands can never interleave. Real Redis does the same. The one exception is the per-second fsync in `everysec` mode, which runs in a helper thread so it doesn't stall clients. In `always` mode a slow fsync pauses all clients, which is also how Redis behaves with `appendfsync always`.