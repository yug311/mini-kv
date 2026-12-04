"""asyncio TCP server speaking a subset of RESP."""
import argparse
import asyncio
import os

from .db import Database
from .replication import attach_replica, follow
from .resp import ProtocolError, error, parse_command


async def handle_client(reader, writer, db):
    buf = bytearray()
    replica_cb = None
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            buf += data

            pos = 0
            replies = []
            bad = False
            try:
                while True:
                    args, new_pos = parse_command(buf, pos)
                    if args is None:
                        break  # incomplete: wait for more bytes
                    pos = new_pos
                    if not args:
                        continue
                    if args[0].upper() == b"SYNC" and replica_cb is None:
                        replica_cb = attach_replica(db, writer)  # this client is a follower
                    else:
                        replies.append(db.execute(args))
            except ProtocolError as e:
                replies.append(error(f"Protocol error: {e}"))
                bad = True

            del buf[:pos]
            if replies:
                writer.write(b"".join(replies))
                await writer.drain()
            if bad:
                break
    except ConnectionError:
        pass
    finally:
        if replica_cb is not None:
            db.listeners.remove(replica_cb)
        writer.close()


async def background(db, policy):
    loop = asyncio.get_running_loop()
    tick = 0
    while True:
        await asyncio.sleep(0.1)
        db.store.sweep()
        tick += 1
        if policy == "everysec" and tick % 10 == 0:
            await loop.run_in_executor(None, db.wal.sync)


async def serve(host, port, path, policy, max_keys=0, replicaof=None):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    db, count, discarded = Database.open(path, policy, max_keys=max_keys)
    db.read_only = replicaof is not None
    print(f"recovered {count} records, discarded {discarded} bad bytes", flush=True)

    server = await asyncio.start_server(lambda r, w: handle_client(r, w, db), host, port)
    tasks = [asyncio.create_task(background(db, policy))]
    if replicaof:
        tasks.append(asyncio.create_task(follow(db, *replicaof)))
    role = f"follower of {replicaof[0]}:{replicaof[1]}" if replicaof else "leader"
    print(f"listening on {host}:{port} (fsync={policy}, {role})", flush=True)
    async with server:
        await server.serve_forever()
    for t in tasks:
        t.cancel()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=6380)
    p.add_argument("--log-file", default="data/mini-kv.wal")
    p.add_argument("--fsync", choices=["always", "everysec"], default="always")
    p.add_argument("--max-keys", type=int, default=0,
                   help="evict least recently used keys beyond this many (0 = unlimited)")
    p.add_argument("--replicaof", metavar="HOST:PORT",
                   help="run as a read-only follower of this leader")
    a = p.parse_args()

    replicaof = None
    if a.replicaof:
        host, _, port = a.replicaof.rpartition(":")
        replicaof = (host, int(port))
    try:
        asyncio.run(serve(a.host, a.port, a.log_file, a.fsync, a.max_keys, replicaof))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()