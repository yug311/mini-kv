"""Minimal RESP (Redis wire protocol) parsing and reply encoding."""
import re

MAX_LINE = 64 * 1024
MAX_ARGS = 1024 * 1024
MAX_BULK = 64 * 1024 * 1024

_INT_RE = re.compile(rb"-?\d+")


class ProtocolError(Exception):
    pass


def parse_int(raw):
    """Strict integer parse. Returns None if raw isn't a plain integer."""
    return int(raw) if _INT_RE.fullmatch(raw) else None


def _read_line(buf, pos):
    end = buf.find(b"\r\n", pos)
    if end == -1:
        if len(buf) - pos > MAX_LINE:
            raise ProtocolError("line too long")
        return None, pos
    return bytes(buf[pos:end]), end + 2


def parse_command(buf, pos=0):
    """Try to parse ONE command from buf starting at pos.

    Returns (args, new_pos), or (None, pos) if the command isn't complete yet
    (wait for more bytes). Raises ProtocolError on garbage.
    An empty list means "blank line / empty array": caller should skip it.
    """
    if pos >= len(buf):
        return None, pos

    # Inline command, e.g. typed over telnet: "PING\r\n"
    if buf[pos] != 42:  # '*'
        line, new_pos = _read_line(buf, pos)
        if line is None:
            return None, pos
        return line.split(), new_pos

    # Array of bulk strings: *<n>\r\n then n x ($<len>\r\n<bytes>\r\n)
    line, p = _read_line(buf, pos)
    if line is None:
        return None, pos
    n = parse_int(line[1:])
    if n is None or n > MAX_ARGS:
        raise ProtocolError("invalid multibulk length")
    if n <= 0:
        return [], p

    args = []
    for _ in range(n):
        if p >= len(buf):
            return None, pos
        if buf[p] != 36:  # '$'
            raise ProtocolError("expected '$'")
        line, p = _read_line(buf, p)
        if line is None:
            return None, pos
        length = parse_int(line[1:])
        if length is None or length < 0 or length > MAX_BULK:
            raise ProtocolError("invalid bulk length")
        if len(buf) < p + length + 2:
            return None, pos
        if buf[p + length:p + length + 2] != b"\r\n":
            raise ProtocolError("bad bulk terminator")
        args.append(bytes(buf[p:p + length]))
        p += length + 2
    return args, p


# ---- replies ----
OK = b"+OK\r\n"
PONG = b"+PONG\r\n"
NULL = b"$-1\r\n"


def integer(n):
    return b":%d\r\n" % n


def bulk(value):
    if value is None:
        return NULL
    return b"$%d\r\n%s\r\n" % (len(value), value)


def error(msg):
    # Strip newlines so user-supplied text can't break the protocol.
    clean = msg.replace("\r", " ").replace("\n", " ")
    return b"-ERR " + clean.encode("utf-8", "replace") + b"\r\n"