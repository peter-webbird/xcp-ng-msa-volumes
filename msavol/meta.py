"""The SR's metadata volume: one JSON document plus the change logs.

  0       slot A  \\  a commit writes the slot that is not current, so a torn
  4 MiB   slot B  /   write can never lose the last good document
  8 MiB   the same for a second, small document, see uses.py
  16 MiB  change logs, 1 MiB aligned

Only the pool master writes the documents. Any host may read them.

A change log is what tapdisk's -C option expects: a 48-byte header followed by
one bit per 64 KiB, least significant bit first. A log counts as "everything
changed", so that a crash can make a backup larger but never incomplete,
  - while its "consistent" flag is clear, which a host does before opening it
    and undoes only after a clean close, or
  - while the document lists it as "unsure", which the master does for each new
    log until it knows that no host still writes with an older one.
"""
import contextlib
import hashlib
import json
import mmap
import os
import struct

MIB = 1 << 20
SLOT = 4 * MIB
SECOND = 2 * SLOT
LOGS = 16 * MIB
VOLUME_SIZE = 8192 * MIB  # thin, so this reserves nothing
SECTOR = 4096
MAGIC = b"MSAVOL01"
SLOT_HEADER = struct.Struct("<8sQQ32s")
LOG_HEADER = struct.Struct("<32si4xQ")
CBT_BLOCK = 65536


class MetaError(Exception):
    pass


def _round_up(n, unit):
    return (n + unit - 1) // unit * unit


class Meta:
    def __init__(self, device, base=0):
        self.device = device
        self.base = base
        self.seq = None

    # O_DIRECT, because other hosts must see writes at once. It needs aligned
    # buffers, and Python 3.6 has no os.preadv.
    def _read(self, offset, length):
        buf = mmap.mmap(-1, _round_up(length, SECTOR))
        fd = os.open(self.device, os.O_RDONLY | os.O_DIRECT)
        try:
            os.lseek(fd, offset, os.SEEK_SET)
            if os.readv(fd, [buf]) != len(buf):
                raise MetaError("short read from the metadata volume")
        finally:
            os.close(fd)
        return buf[:length]

    def _write(self, offset, data):
        buf = mmap.mmap(-1, _round_up(len(data), SECTOR))
        buf.write(data)
        fd = os.open(self.device, os.O_RDWR | os.O_DIRECT | os.O_SYNC)
        try:
            os.lseek(fd, offset, os.SEEK_SET)
            if os.writev(fd, [buf]) != len(buf):
                raise MetaError("short write to the metadata volume")
        finally:
            os.close(fd)

    # -- document ----------------------------------------------------------

    def _slot(self, index):
        """(seq, document bytes) or None if this slot is not valid."""
        magic, seq, length, digest = SLOT_HEADER.unpack(
            self._read(self.base + index * SLOT, SLOT_HEADER.size))
        if magic != MAGIC or not 0 < length <= SLOT - SECTOR:
            return None
        body = self._read(self.base + index * SLOT + SECTOR, length)
        if hashlib.sha256(struct.pack("<Q", seq) + body).digest() != digest:
            return None
        return seq, body

    def blank(self):
        """Whether nothing was ever written here."""
        return not any(any(self._read(self.base + index * SLOT, SLOT_HEADER.size))
                       for index in (0, 1))

    def load(self):
        # While the master commits, the newest slot can be unreadable and the other
        # one out of date. Two equal readings in a row rule that out.
        before = None
        for _ in range(10):
            newest = max((s for s in (self._slot(0), self._slot(1)) if s), default=None)
            if newest and newest == before:
                self.seq, body = newest
                return json.loads(body.decode())
            before = newest
        raise MetaError("no valid metadata on %s" % self.device)

    def commit(self, doc):
        body = json.dumps(doc, sort_keys=True).encode()
        if len(body) > SLOT - SECTOR:
            raise MetaError("metadata is full: delete some disks")
        current = [s[0] for s in (self._slot(0), self._slot(1)) if s]
        if max(current) != self.seq:
            raise MetaError("another host changed the metadata: is there a second "
                            "pool master?")
        self._store(self.seq + 1, body)

    def format(self, doc):
        self._write(self.base, bytes(SECTOR))
        self._write(self.base + SLOT, bytes(SECTOR))
        self._store(1, json.dumps(doc, sort_keys=True).encode())

    def _store(self, seq, body):
        start = self.base + (seq % 2) * SLOT
        digest = hashlib.sha256(struct.pack("<Q", seq) + body).digest()
        self._write(start + SECTOR, body)
        self._write(start, SLOT_HEADER.pack(MAGIC, seq, len(body), digest))
        self.seq = seq

    # -- change logs: {"off": byte offset, "size": disk size} ---------------

    @staticmethod
    def log_length(size):
        return _round_up(LOG_HEADER.size + bitmap_bytes(size), MIB)

    def new_log(self, doc, size):
        """Picks free space and writes an empty, unsure log. The caller commits."""
        used = sorted((g["off"], self.log_length(g["size"])) for g in _logs(doc))
        length, offset = self.log_length(size), LOGS
        for start, taken in used:
            if offset + length <= start:
                break
            offset = max(offset, start + taken)
        if offset + length > VOLUME_SIZE:
            raise MetaError("no room for another change log")
        new = {"off": offset, "size": size}
        doc["unsure"] = [o for o in doc["unsure"] if o in dict(used)] + [offset]
        self._write(offset, self._header(new, True) + bytes(bitmap_bytes(size)))
        return new

    @staticmethod
    def _header(item, clean):
        return LOG_HEADER.pack(bytes(32), int(clean), item["size"])

    def is_clean(self, item):
        return LOG_HEADER.unpack(self._read(item["off"], LOG_HEADER.size))[1] == 1

    def claim(self, item):
        """Before opening a log. Returns whether it was clean."""
        clean = self.is_clean(item)
        if clean:
            self.set_clean(item, False)
        else:  # writes were lost, so record them all
            self._write(item["off"], self._header(item, False) +
                        _ones(item["size"]).to_bytes(bitmap_bytes(item["size"]),
                                                     "little"))
        return clean

    def set_clean(self, item, clean):
        """Only for a log no tapdisk has open: its page cache would undo this."""
        head = bytearray(self._read(item["off"], SECTOR))
        head[:LOG_HEADER.size] = self._header(item, clean)
        self._write(item["off"], bytes(head))

    def bitmap(self, doc, item, flushed=False):
        """The log as an integer with bit n set if block n changed."""
        if item["off"] in doc["unsure"] or not (flushed or self.is_clean(item)):
            return _ones(item["size"])
        raw = self._read(item["off"], LOG_HEADER.size + bitmap_bytes(item["size"]))
        return int.from_bytes(raw[LOG_HEADER.size:], "little")


def blocks(size):
    return (size + CBT_BLOCK - 1) // CBT_BLOCK


def bitmap_bytes(size):
    return (blocks(size) + 7) // 8


def _ones(size):
    return (1 << blocks(size)) - 1


def _logs(doc):
    yield from doc["leaked"]
    for rec in doc["vdis"].values():
        if rec["log"]:
            yield rec["log"]
        for seg in rec["segs"]:
            yield seg["log"]


_REVERSED = bytes(int("{:08b}".format(i)[::-1], 2) for i in range(256))


def xapi_bitmap(bits, size):
    """XAPI wants the first block in the most significant bit of each byte."""
    return (bits & _ones(size)).to_bytes(bitmap_bytes(size), "little").translate(_REVERSED)


@contextlib.contextmanager
def editing(meta):
    """Load, change, commit. The caller holds the SR lock."""
    doc = meta.load()
    yield doc
    meta.commit(doc)
