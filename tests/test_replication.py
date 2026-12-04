import subprocess
import sys
import time

from scripts.crash_test import ROOT, free_port, wait_ready


def start(port, log, *extra):
    return subprocess.Popen(
        [sys.executable, "-m", "mini_kv.server", "--port", str(port),
         "--log-file", log, "--fsync", "everysec", *extra],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def wait_until(check, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return False


def test_follower_copies_writes_and_catches_up_after_kill_9(tmp_path):
    lport, fport = free_port(), free_port()
    follower_args = (fport, str(tmp_path / "follower.wal"), "--replicaof", f"127.0.0.1:{lport}")
    leader = start(lport, str(tmp_path / "leader.wal"))
    follower = None
    try:
        lc = wait_ready(leader, lport)
        follower = start(*follower_args)
        fc = wait_ready(follower, fport)

        lc.call(b"SET", b"a", b"1")
        lc.call(b"SET", b"b", b"2")
        assert wait_until(lambda: fc.call(b"GET", b"b") == b"2")
        assert fc.call(b"GET", b"a") == b"1"
        assert fc.call(b"SET", b"x", b"y").startswith(b"-ERR")  # followers are read-only

        fc.close()
        follower.kill()  # kill -9 the follower
        follower.wait()

        lc.call(b"SET", b"c", b"3")  # the leader keeps going without it
        lc.call(b"DEL", b"a")

        follower = start(*follower_args)
        fc = wait_ready(follower, fport)
        assert wait_until(lambda: fc.call(b"GET", b"c") == b"3")
        assert fc.call(b"GET", b"a") is None
        assert fc.call(b"GET", b"b") == b"2"
    finally:
        for proc in (leader, follower):
            if proc is not None:
                proc.kill()
                proc.wait()