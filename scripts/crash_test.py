"""Real crash test: kill -9 a live server in the middle of traffic, restart it,
and check that every write the server acknowledged is still there.

Run:  python -m scripts.crash_test --cycles 30 --fsync always
"""
import argparse
import os
import random
import socket
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------- a tiny RESP client (independent of the server's parser on purpose) ----------

def encode(*parts):
    out = b"*%d\r\n" % len(parts)
    for p in parts:
        out += b"$%d\r\n%s\r\n" % (len(p), p)
    return out


class Conn:
    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        self.buf = b""

    def _fill(self):
        chunk = self.sock.recv(65536)
        if not chunk:
            raise ConnectionError("server closed the connection")
        self.buf += chunk

    def _line(self):
        while b"\r\n" not in self.buf:
            self._fill()
        line, self.buf = self.buf.split(b"\r\n", 1)
        return line

    def call(self, *parts):
        """Send one command, return the reply: bytes line for +/-, int, value, or None."""
        self.sock.sendall(encode(*parts))
        line = self._line()
        kind, rest = line[:1], line[1:]
        if kind in (b"+", b"-"):
            return line
        if kind == b":":
            return int(rest)
        if kind == b"$":
            n = int(rest)
            if n < 0:
                return None
            while len(self.buf) < n + 2:
                self._fill()
            value, self.buf = self.buf[:n], self.buf[n + 2:]
            return value
        raise RuntimeError(f"unexpected reply {line!r}")

    def close(self):
        self.sock.close()


# ---------- server process helpers ----------

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_server(port, log_path, policy, out):
    return subprocess.Popen(
        [sys.executable, "-m", "mini_kv.server", "--port", str(port),
         "--log-file", log_path, "--fsync", policy],
        cwd=ROOT, stdout=out, stderr=out,
    )


def wait_ready(proc, port):
    deadline = time.time() + 10
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("server exited during startup")
        try:
            conn = Conn(port)
            if conn.call(b"PING") == b"+PONG":
                return conn
            conn.close()
        except OSError:
            time.sleep(0.05)
    raise RuntimeError("server did not start within 10 seconds")


# ---------- the clients ----------

class Worker(threading.Thread):
    """Writes in a loop until the server dies. Each worker owns its own keys,
    so it has at most one write in flight at any moment."""

    def __init__(self, wid, port, seed, tag):
        super().__init__(daemon=True)
        self.wid = wid
        self.port = port
        self.tag = tag
        self.rng = random.Random(seed)
        self.keys = [b"w%d-k%d" % (wid, i) for i in range(5)]
        self.acked = {}        # key -> value (None = deleted): last ACKNOWLEDGED state
        self.in_flight = None  # (key, value) sent, reply not seen: may or may not be saved
        self.n_acked = 0
        self.error = None

    def run(self):
        try:
            conn = Conn(self.port)
            n = 0
            while True:
                key = self.rng.choice(self.keys)
                if self.rng.random() < 0.2:
                    value = None
                    self.in_flight = (key, None)
                    reply = conn.call(b"DEL", key)
                    ok = isinstance(reply, int)
                else:
                    n += 1
                    # unique value, random size so records vary from tiny to ~3 KB
                    value = b"%s-w%d-n%d-" % (self.tag, self.wid, n) + b"x" * self.rng.randrange(3000)
                    self.in_flight = (key, value)
                    reply = conn.call(b"SET", key, value)
                    ok = reply == b"+OK"
                if not ok:
                    raise RuntimeError(f"unexpected reply {reply!r}")
                self.acked[key] = value   # reply seen: the server PROMISED this is saved
                self.in_flight = None
                self.n_acked += 1
        except OSError:
            pass  # server was killed: expected
        except Exception as e:
            self.error = e


# ---------- the check ----------

def describe(v):
    return "missing" if v is None else f"{v[:24]!r}... ({len(v)} bytes)"


def verify(conn, crew, baseline, crash_no):
    problems = []
    for w in crew:
        for key in w.keys:
            last_acked = w.acked[key] if key in w.acked else baseline.get(key)
            allowed = [last_acked]
            if w.in_flight and w.in_flight[0] == key:
                allowed.append(w.in_flight[1])
            actual = conn.call(b"GET", key)
            if actual not in allowed:
                problems.append(
                    f"after crash {crash_no}: {key.decode()} should be {describe(last_acked)} "
                    f"(or the in-flight write), but the server has {describe(actual)}"
                )
            baseline[key] = actual  # what the server really has is the truth going forward
    return problems


def run(cycles=10, seed=0, policy="always", workers=4, verbose=False):
    rng = random.Random(seed)
    baseline = {}
    total_acked = 0
    cycles_done = 0
    problems = []

    with tempfile.TemporaryDirectory() as tmp:
        log_path = os.path.join(tmp, "crash.wal")
        out_path = os.path.join(tmp, "server.out")
        port = free_port()

        with open(out_path, "ab") as out:
            crew, crew_acked = [], 0
            for cycle in range(cycles + 1):  # the last pass only verifies
                proc = start_server(port, log_path, policy, out)
                try:
                    conn = wait_ready(proc, port)
                    problems += verify(conn, crew, baseline, cycle)
                    conn.close()
                    if crew and verbose and not problems:
                        print(f"  crash {cycle}/{cycles}: {crew_acked} acked writes, all present after restart")
                    if crew:
                        cycles_done += 1
                    if problems or cycle == cycles:
                        break

                    crew = [Worker(i, port, rng.randrange(2**32), b"c%d" % cycle) for i in range(workers)]
                    for w in crew:
                        w.start()
                    time.sleep(rng.uniform(0.1, 0.8))
                    if proc.poll() is not None:
                        raise RuntimeError("server died on its own before we killed it")
                    proc.kill()   # SIGKILL: identical to `kill -9`, no chance to clean up
                    proc.wait()
                    for w in crew:
                        w.join()
                        if w.error:
                            raise RuntimeError(f"client error: {w.error!r}")
                    crew_acked = sum(w.n_acked for w in crew)
                    total_acked += crew_acked
                except RuntimeError as e:
                    with open(out_path, "rb") as f:
                        tail = f.read()[-2000:].decode(errors="replace")
                    raise RuntimeError(f"{e}\n--- server output ---\n{tail}") from None
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait()

    return {"cycles": cycles_done, "acked": total_acked, "problems": problems}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--cycles", type=int, default=20)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--fsync", choices=["always", "everysec"], default="always")
    p.add_argument("--workers", type=int, default=4)
    a = p.parse_args()

    result = run(a.cycles, a.seed, a.fsync, a.workers, verbose=True)
    if result["problems"]:
        print("FAIL: acknowledged data was lost")
        for line in result["problems"]:
            print("  ", line)
        sys.exit(1)
    print(f"PASS: {result['acked']} acknowledged writes, {result['cycles']} kill -9 cycles, "
          f"0 lost (fsync={a.fsync}, seed={a.seed})")


if __name__ == "__main__":
    main()