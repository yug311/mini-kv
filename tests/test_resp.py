import pytest

from mini_kv.resp import (
    NULL,
    OK,
    ProtocolError,
    bulk,
    error,
    integer,
    parse_command,
    parse_int,
)


def cmd(*parts):
    """Build the RESP bytes a real client would send for these arguments."""
    out = b"*%d\r\n" % len(parts)
    for p in parts:
        out += b"$%d\r\n%s\r\n" % (len(p), p)
    return out


# ---------- parsing good input ----------

def test_parses_one_command():
    data = cmd(b"SET", b"name", b"alice")
    args, pos = parse_command(data)
    assert args == [b"SET", b"name", b"alice"]
    assert pos == len(data)  # consumed everything


def test_works_on_bytearray_like_the_server_uses():
    data = bytearray(cmd(b"GET", b"k"))
    args, pos = parse_command(data)
    assert args == [b"GET", b"k"]


def test_two_commands_in_one_read():
    data = cmd(b"SET", b"a", b"1") + cmd(b"GET", b"a")
    first, pos = parse_command(data)
    second, pos2 = parse_command(data, pos)
    assert first == [b"SET", b"a", b"1"]
    assert second == [b"GET", b"a"]
    assert pos2 == len(data)


def test_value_can_contain_crlf_and_binary():
    # Bulk strings are length-prefixed, so \r\n inside a value is fine.
    value = b"line1\r\nline2\x00\xff"
    args, _ = parse_command(cmd(b"SET", b"k", value))
    assert args[2] == value


def test_empty_value():
    args, _ = parse_command(cmd(b"SET", b"k", b""))
    assert args == [b"SET", b"k", b""]


def test_inline_command():
    # What you get typing into telnet or nc
    args, pos = parse_command(b"PING\r\n")
    assert args == [b"PING"]
    assert pos == 6


def test_blank_lines_and_empty_arrays_give_empty_list():
    assert parse_command(b"\r\n") == ([], 2)
    assert parse_command(b"*0\r\n") == ([], 4)


# ---------- partial input (the TCP framing trap) ----------

def test_incomplete_at_every_cut_point():
    data = cmd(b"SET", b"name", b"alice")
    for cut in range(len(data)):  # every prefix shorter than the full command
        args, pos = parse_command(data[:cut])
        assert args is None, f"cut at {cut} should be incomplete"
        assert pos == 0  # nothing consumed, so the caller keeps the bytes


def test_complete_command_followed_by_partial_one():
    data = cmd(b"GET", b"a") + cmd(b"GET", b"b")[:7]
    first, pos = parse_command(data)
    assert first == [b"GET", b"a"]
    second, pos2 = parse_command(data, pos)
    assert second is None
    assert pos2 == pos


def test_empty_buffer():
    assert parse_command(b"") == (None, 0)


def test_dribbled_one_byte_at_a_time():
    # Simulates the worst-case network: bytes arrive one by one.
    data = cmd(b"SET", b"name", b"alice") + cmd(b"GET", b"name")
    buf = bytearray()
    results = []
    for byte in data:
        buf.append(byte)
        pos = 0
        while True:
            args, new_pos = parse_command(buf, pos)
            if args is None:
                break
            results.append(args)
            pos = new_pos
        del buf[:pos]
    assert results == [[b"SET", b"name", b"alice"], [b"GET", b"name"]]
    assert buf == b""


# ---------- malformed input must raise, never crash or hang ----------

@pytest.mark.parametrize("bad", [
    b"*abc\r\n",                   # array length isn't a number
    b"*99999999999\r\n",           # absurd array length
    b"*1\r\nSET\r\n",              # element doesn't start with $
    b"*1\r\n$-5\r\n",              # negative bulk length
    b"*1\r\n$abc\r\n",             # bulk length isn't a number
    b"*1\r\n$99999999999\r\n",     # absurd bulk length
    b"*1\r\n$3\r\nSETxx",          # bulk data not followed by \r\n
])
def test_malformed_input_raises(bad):
    with pytest.raises(ProtocolError):
        parse_command(bad)


def test_endless_line_without_newline_raises():
    # A client that never sends \r\n must not make us buffer forever.
    with pytest.raises(ProtocolError):
        parse_command(b"A" * (64 * 1024 + 10))


# ---------- helpers ----------

def test_parse_int():
    assert parse_int(b"10") == 10
    assert parse_int(b"-3") == -3
    for bad in (b"abc", b"1.5", b"", b" 5", b"+5", b"5 "):
        assert parse_int(bad) is None


def test_reply_encoding():
    assert OK == b"+OK\r\n"
    assert NULL == b"$-1\r\n"
    assert bulk(b"alice") == b"$5\r\nalice\r\n"
    assert bulk(b"") == b"$0\r\n\r\n"
    assert bulk(None) == NULL
    assert integer(1) == b":1\r\n"
    assert integer(0) == b":0\r\n"


def test_error_reply_cannot_inject_extra_lines():
    # A newline inside an error message would let user input forge replies.
    assert error("bad\r\nthing") == b"-ERR bad  thing\r\n"