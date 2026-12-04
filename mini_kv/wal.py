"""Write-ahead log: an append-only file of checksummed records."""
import fcntl
import os
import struct
import zlib

HEADER = struct.Struct(">II")  # payload length, crc32(payload)
U32 = struct.Struct(">I")


def encode_payload(args):
    parts = [U32.pack(len(args))]
    for a in args:
        parts.append(U32.pack(len(a)))
        parts.append(a)
    return b"".join(parts)


def decode_payload(payload):
    try:
        (count,) = U32.unpack_from(payload, 0)
        pos = 4
        args = []
        for _ in range(count):
            (n,) = U32.unpack_from(payload, pos)
            pos += 4
            if pos + n > len(payload):
                raise ValueError("argument runs past end of record")
            args.append(payload[pos:pos + n])
            pos += n
    except struct.error as e:
        raise ValueError(str(e))
    if pos != len(payload):
        raise ValueError("trailing bytes in record")
    return args


class WAL:
    def __init__(self, path, policy="always"):
        if policy not in ("always", "everysec"):
            raise ValueError("policy must be 'always' or 'everysec'")
        self.path = path
        self.policy = policy
        self._fd = None
        self._size = 0
        self._dirty = False

    def recover(self, apply):
        """Replay good records through apply(args), cut off any bad tail,
        and open the log for appending. Returns (records, discarded_bytes)."""
        try:
            with open(self.path, "rb") as f:
                data = f.read()
        except FileNotFoundError:
            data = b""

        pos = 0
        count = 0
        while pos + HEADER.size <= len(data):
            length, crc = HEADER.unpack_from(data, pos)
            start = pos + HEADER.size
            end = start + length
            if end > len(data):
                break  # payload cut short: torn record
            payload = data[start:end]
            if zlib.crc32(payload) != crc:
                break  # damaged record
            try:
                args = decode_payload(payload)
            except ValueError:
                break
            apply(args)
            count += 1
            pos = end

        discarded = len(data) - pos
        if discarded:
            os.truncate(self.path, pos)  # remove the bad tail
        self._open()
        self._size = pos
        if discarded:
            self._fsync()
        return count, discarded

    def append(self, payload):
        """Write one record. With policy 'always', it is on disk when this returns."""
        record = HEADER.pack(len(payload), zlib.crc32(payload)) + payload
        try:
            self._write_all(record)
            if self.policy == "always":
                self._fsync()
        except OSError:
            try:
                os.ftruncate(self._fd, self._size)  # undo partial write
            except OSError:
                pass
            raise
        self._size += len(record)
        if self.policy != "always":
            self._dirty = True

    def sync(self):
        """Used by the 'everysec' policy."""
        if self._dirty:
            self._dirty = False
            self._fsync()

    def close(self):
        if self._fd is not None:
            self.sync()
            os.close(self._fd)
            self._fd = None

    # ---- internals ----
    def _open(self):
        created = not os.path.exists(self.path)
        self._fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        if created:
            dfd = os.open(os.path.dirname(os.path.abspath(self.path)), os.O_RDONLY)
            try:
                os.fsync(dfd)  # make the new file's directory entry durable
            finally:
                os.close(dfd)

    def _write_all(self, data):
        view = memoryview(data)
        while view:
            n = os.write(self._fd, view)
            view = view[n:]

    def _fsync(self):
        full = getattr(fcntl, "F_FULLFSYNC", None)  # macOS: really flush the disk
        if full is not None:
            try:
                fcntl.fcntl(self._fd, full)
                return
            except OSError:
                pass
        os.fsync(self._fd)