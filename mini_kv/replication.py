"""Async leader-follower replication: snapshot first, then stream log records."""
import asyncio

from .resp import ProtocolError, parse_command

ARITY = {b"SET": 3, b"DEL": 2, b"PEXPIREAT": 3}  # the only records a leader may send


def encode_command(args):
    out = [b"*%d\r\n" % len(args)]
    for a in args:
        out.append(b"$%d\r\n%s\r\n" % (len(a), a))
    return b"".join(out)


# ---------- leader side ----------

def attach_replica(db, writer):
    """Send a full snapshot, then register a callback that streams every new record.
    Runs without awaiting, so no write can slip in between snapshot and stream."""
    out = [encode_command([b"RESET"])]
    for key, value in db.store.data.items():
        out.append(encode_command([b"SET", key, value]))
        deadline = db.store.expires.get(key)
        if deadline is not None:
            out.append(encode_command([b"PEXPIREAT", key, b"%d" % deadline]))
    writer.write(b"".join(out))

    def send(record):
        if not writer.is_closing():
            writer.write(encode_command(record))  # fire and forget: this is what makes it async

    db.listeners.append(send)
    return send


# ---------- follower side ----------

def apply_replicated(db, args):
    if args[0] == b"RESET":
        for key in list(db.store.data):  # start from empty, logged like any other change
            db._commit([b"DEL", key])
        return
    if ARITY.get(args[0]) != len(args):
        raise ProtocolError(f"bad replication record {args[0]!r}")
    db._commit(args)


async def follow(db, host, port):
    """Stay connected to the leader forever, reconnecting (full resync) after any drop."""
    while True:
        try:
            reader, writer = await asyncio.open_connection(host, port)
            writer.write(encode_command([b"SYNC"]))
            await writer.drain()
            print(f"replicating from {host}:{port}", flush=True)
            buf = bytearray()
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                buf += data
                pos = 0
                while True:
                    args, pos = parse_command(buf, pos)
                    if args is None:
                        break
                    if args:
                        apply_replicated(db, args)
                del buf[:pos]
        except (OSError, ProtocolError) as e:
            print(f"replication link down: {e}", flush=True)
        await asyncio.sleep(1)