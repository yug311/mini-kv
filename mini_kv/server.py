"""asyncio TCP server speaking a subset of RESP."""
import argparse
import asyncio
import os

from .db import Database
from .resp import ProtocolError, error, parse_command


async def handle_client(reader, writer, db):
    buf = bytearray()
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
                    if args:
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


async def serve(host, port, path, policy):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    db, count, discarded = Database.open(path, policy)
    print(f"recovered {count} records, discarded {discarded} bad bytes", flush=True)

    server = await asyncio.start_server(lambda r, w: handle_client(r, w, db), host, port)
    sweeper = asyncio.create_task(background(db, policy))
    print(f"listening on {host}:{port} (fsync={policy})", flush=True)
    async with server:
        await server.serve_forever()
    sweeper.cancel()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=6380)
    p.add_argument("--log-file", default="data/mini-kv.wal")
    p.add_argument("--fsync", choices=["always", "everysec"], default="always")
    a = p.parse_args()
    try:
        asyncio.run(serve(a.host, a.port, a.log_file, a.fsync))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()