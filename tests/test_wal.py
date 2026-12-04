import os
import zlib

import pytest

from mini_kv.wal import HEADER, WAL, decode_payload, encode_payload

RECORDS = [
    [b"SET", b"a", b"1"],
    [b"SET", b"b", b"22"],
    [b"DEL", b"a"],
]


# ---------- helpers ----------

def write_records(path, records, policy="always"):
    """Write records through the real WAL, return the raw file bytes."""
    wal = WAL(path, policy)
    wal.recover(lambda args: None)
    for r in records:
        wal.append(encode_payload(r))
    wal.close()
    with open(path, "rb") as f:
        return f.read()


def record_ends(records):
    """Byte offset where each record ends in the file."""
    ends, total = [], 0
    for r in records:
        total += HEADER.size + len(encode_payload(r))
        ends.append(total)
    return ends


def recover(path):
    got = []
    wal = WAL(path)
    count, discarded = wal.recover(got.append)
    wal.close()
    return got, count, discarded


def overwrite(path, data):
    with open(path, "wb") as f:
        f.write(data)


# ---------- payload encoding ----------

@pytest.mark.parametrize("args", [
    [],
    [b""],
    [b"SET", b"k", b"v"],
    [b"\x00\xff\r\n", b"binary"],
])
def test_payload_round_trip(args):
    assert decode_payload(encode_payload(args)) == args


@pytest.mark.parametrize("bad", [
    b"",                                                        # no count at all
    encode_payload([b"x"])[:-1],                                # last arg cut short
    (2).to_bytes(4, "big") + (1).to_bytes(4, "big") + b"x",     # count says 2, only 1 arg
    (1).to_bytes(4, "big") + (100).to_bytes(4, "big") + b"abc", # arg claims 100 bytes
    encode_payload([b"x"]) + b"junk",                           # trailing bytes
])
def test_decode_rejects_garbage(bad):
    with pytest.raises(ValueError):
        decode_payload(bad)


# ---------- basic behavior ----------

def test_fresh_log(tmp_path):
    path = str(tmp_path / "t.wal")
    got, count, discarded = recover(path)
    assert (got, count, discarded) == ([], 0, 0)
    assert os.path.exists(path)  # recovery creates it


def test_round_trip(tmp_path):
    path = str(tmp_path / "t.wal")
    write_records(path, RECORDS)
    got, count, discarded = recover(path)
    assert got == RECORDS
    assert count == 3
    assert discarded == 0


def test_invalid_policy_rejected(tmp_path):
    with pytest.raises(ValueError):
        WAL(str(tmp_path / "t.wal"), policy="sometimes")


def test_everysec_data_is_in_the_file_before_sync(tmp_path):
    # In everysec mode we skip fsync, but write() still hands the bytes to the OS,
    # so another reader (or a restarted server after kill -9) sees them.
    path = str(tmp_path / "t.wal")
    wal = WAL(path, policy="everysec")
    wal.recover(lambda args: None)
    wal.append(encode_payload(RECORDS[0]))
    with open(path, "rb") as f:
        assert len(f.read()) == record_ends(RECORDS[:1])[0]
    wal.close()


# ---------- crash simulation ----------

def test_torn_tail_at_every_cut_point(tmp_path):
    path = str(tmp_path / "t.wal")
    full = write_records(path, RECORDS)
    ends = record_ends(RECORDS)
    assert ends[-1] == len(full)

    # Pretend the server died after exactly `cut` bytes reached the file.
    for cut in range(len(full) + 1):
        overwrite(path, full[:cut])
        got, count, discarded = recover(path)

        complete = [e for e in ends if e <= cut]
        last_good_end = complete[-1] if complete else 0

        assert got == RECORDS[:len(complete)], f"wrong records at cut {cut}"
        assert count == len(complete)
        assert discarded == cut - last_good_end
        assert os.path.getsize(path) == last_good_end  # bad tail removed


def test_appends_after_recovery_survive_next_restart(tmp_path):
    path = str(tmp_path / "t.wal")
    full = write_records(path, RECORDS[:2])
    # A crash left a half-written record: its header claims 80 bytes, few exist.
    overwrite(path, full + b"\x00\x00\x00\x50\x12\x34\x56\x78partial")

    wal = WAL(path)
    wal.recover(lambda args: None)         # trims the garbage
    wal.append(encode_payload(RECORDS[2]))  # new write after recovery
    wal.close()

    got, count, discarded = recover(path)   # second restart
    assert got == RECORDS                   # the new write was not lost
    assert discarded == 0


# ---------- corruption ----------

def test_flipped_payload_byte_is_detected(tmp_path):
    path = str(tmp_path / "t.wal")
    full = bytearray(write_records(path, RECORDS))
    ends = record_ends(RECORDS)

    full[ends[0] + HEADER.size + 5] ^= 0xFF  # damage inside record 2's payload
    overwrite(path, bytes(full))

    got, count, discarded = recover(path)
    assert got == RECORDS[:1]
    assert discarded == len(full) - ends[0]
    assert os.path.getsize(path) == ends[0]


def test_flipped_checksum_byte_is_detected(tmp_path):
    path = str(tmp_path / "t.wal")
    full = bytearray(write_records(path, RECORDS))
    ends = record_ends(RECORDS)

    full[ends[0] + 5] ^= 0x01  # inside record 2's crc field
    overwrite(path, bytes(full))

    got, _, _ = recover(path)
    assert got == RECORDS[:1]


def test_absurd_length_in_header_is_treated_as_torn(tmp_path):
    path = str(tmp_path / "t.wal")
    full = bytearray(write_records(path, RECORDS))
    ends = record_ends(RECORDS)

    full[ends[0]:ends[0] + 4] = b"\xff\xff\xff\xff"  # record 2 claims 4 GB
    overwrite(path, bytes(full))

    got, _, _ = recover(path)
    assert got == RECORDS[:1]


def test_valid_checksum_but_undecodable_payload_stops_recovery(tmp_path):
    path = str(tmp_path / "t.wal")
    full = write_records(path, RECORDS[:1])
    payload = b"\x00\x00"  # too short to even hold an argument count
    bad_record = HEADER.pack(len(payload), zlib.crc32(payload)) + payload
    overwrite(path, full + bad_record)

    got, count, discarded = recover(path)
    assert got == RECORDS[:1]
    assert discarded == len(bad_record)