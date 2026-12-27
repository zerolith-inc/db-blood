"""Finite run-format oracle, not an on-disk implementation for the product."""
from itertools import combinations, product
from pathlib import Path
from struct import Struct
from zlib import crc32

# All integers are big-endian. CRC covers the header (including offset) and body.
HEADER = Struct(">4sBBHQQQQII")
CRC = Struct(">I")
ENTRY = Struct(">BIBB")        # key, version, tag, one-byte value or zero
BLOCK = Struct(">IIBBH")       # byte offset, extent, min key, max key, count
FOOTER = Struct(">IIII")       # directory offset, extent, entry count, file length
OVERHEAD = HEADER.size + CRC.size
DATA, DIRECTORY, TRAILER = 1, 2, 3
DELETE, NULL, EMPTY, VALUE = range(4)
IDENTITY = (1, 4, 17)
# Row at v4 masks an inherited value. v2 is obsolete at every retained cut.
ROWS = ((1, 5, VALUE, 51), (1, 4, DELETE, 0), (1, 3, NULL, 0),
        (1, 2, VALUE, 12), (1, 1, VALUE, 11), (2, 2, EMPTY, 0), (3, 4, VALUE, 0))
BASE = {1: b"x", 2: b"y"}
SNAPSHOTS = {0: BASE, 1: {1: b"\x0b", 2: b"y"}, 3: {1: None, 2: b""},
             4: {2: b"", 3: b"\0"}, 5: {1: b"3", 2: b"", 3: b"\0"}}


class InvalidRecord(ValueError):
    pass


def require(condition):
    if not condition:
        raise InvalidRecord("invalid reference run")


def seal(body):
    return body + CRC.pack(crc32(body))


def frame(kind, offset, payload):
    return seal(HEADER.pack(b"ZR01", 1, kind, 0, *IDENTITY, offset, len(payload), len(payload)) + payload)


def encode(rows, splits):
    body = directory = b""
    ends = (0, *splits, len(rows))
    for lo, hi in zip(ends, ends[1:]):
        block = rows[lo:hi]
        data = frame(DATA, len(body), b"".join(ENTRY.pack(*r) for r in block))
        directory += BLOCK.pack(len(body), len(data), block[0][0], block[-1][0], len(block))
        body += data
    index = frame(DIRECTORY, len(body), directory)
    size = len(body) + len(index) + OVERHEAD + FOOTER.size
    return body + index + frame(TRAILER, len(body) + len(index),
                                FOOTER.pack(len(body), len(index), len(rows), size))


def read(blob, kind, offset, extent):
    require(0 <= offset <= len(blob) and OVERHEAD <= extent <= len(blob) - offset)
    header = HEADER.unpack_from(blob, offset)
    require(header[:-2] == (b"ZR01", 1, kind, 0, *IDENTITY, offset))
    require(header[-2] == header[-1] == extent - OVERHEAD <= 4096)
    end = offset + extent - CRC.size
    require(crc32(blob[offset:end]) == CRC.unpack_from(blob, end)[0])
    return blob[offset + HEADER.size:end]


def validate(blob):
    tail = len(blob) - OVERHEAD - FOOTER.size
    start, size, count, total = FOOTER.unpack(read(blob, TRAILER, tail, len(blob) - tail))
    require(total == len(blob) and start + size == tail)
    raw = read(blob, DIRECTORY, start, size)
    require(raw and len(raw) % BLOCK.size == 0)
    blocks = []
    expected = 0
    previous = None
    for offset, extent, low, high, n in BLOCK.iter_unpack(raw):
        require(offset == expected and n > 0 and extent == OVERHEAD + n * ENTRY.size)
        block = list(ENTRY.iter_unpack(read(blob, DATA, offset, extent)))
        require((low, high) == (block[0][0], block[-1][0]))
        for key, version, tag, value in block:
            require(version > 0 and (tag == VALUE or (tag in (DELETE, NULL, EMPTY) and not value)))
            order = (key, -version)
            require(previous is None or previous < order)
            previous = order
        blocks.append((low, high, block))
        expected += extent
    require(expected == start and sum(len(b) for _, _, b in blocks) == count)
    return blocks


def scan(blocks, cut, start, end):
    result = {k: v for k, v in BASE.items() if start <= k < end}
    seen = set()
    for low, high, block in blocks:
        if high < start or low >= end:
            continue
        for key, version, tag, value in block:
            if key in seen or version > cut or not start <= key < end:
                continue
            seen.add(key)
            if tag == DELETE:
                result.pop(key, None)
            else:
                result[key] = {NULL: None, EMPTY: b"", VALUE: bytes([value])}[tag]
    return sorted(result.items())


def compare(rows):
    count = 0
    for size in range(len(rows)):
        for splits in combinations(range(1, len(rows)), size):
            blocks = validate(encode(rows, splits))
            for cut, expected in SNAPSHOTS.items():
                for start, end in combinations_with_empty():
                    want = sorted((k, v) for k, v in expected.items() if start <= k < end)
                    actual = scan(blocks, cut, start, end)
                    if want != actual:
                        raise AssertionError((splits, cut, start, end, want, actual))
                    count += 1
    return count


def combinations_with_empty():
    return ((lo, hi) for lo, hi in product(range(5), repeat=2) if lo <= hi)


def reject(blob):
    try:
        validate(blob)
    except InvalidRecord:
        return
    raise AssertionError(("accepted malformed run", blob.hex()))


def faults(blob):
    for n in range(len(blob)):
        reject(blob[:n])
        for bit in range(8):
            reject(blob[:n] + bytes([blob[n] ^ (1 << bit)]) + blob[n+1:])
    reject(blob + b"\0")
    # Each entry occupies seven bytes. Test the two adjacent complete-block sizes.
    valid = tuple((1, n, VALUE, 0) for n in range(585, 0, -1))
    validate(encode(valid, ()))
    reject(encode(((1, 586, VALUE, 0), *valid), ()))
    # The framing limit is exact even though a run's entries are seven bytes each.
    for size in (4096, 4097):
        record = frame(DATA, 0, bytes(size))
        try:
            read(record, DATA, 0, len(record))
        except InvalidRecord:
            if size == 4096:
                raise
        else:
            if size == 4097:
                raise AssertionError("oversized record accepted")
    # Re-seal after mutation to distinguish structural checks from CRC checks.
    first = OVERHEAD + 2 * ENTRY.size
    for field in range(10):
        header = list(HEADER.unpack_from(blob))
        header[field] = b"BAD!" if field == 0 else header[field] + 1
        reject(seal(HEADER.pack(*header) + blob[HEADER.size:first-CRC.size]) + blob[first:])
    tail = len(blob) - OVERHEAD - FOOTER.size
    start, _, _, _ = FOOTER.unpack_from(blob, tail + HEADER.size)
    for layout, offset, end in ((BLOCK, start, tail), (FOOTER, tail, len(blob))):
        body = blob[offset+HEADER.size:end-CRC.size]
        for field in range(len(layout.unpack_from(body))):
            fields = list(layout.unpack_from(body))
            fields[field] += 1
            payload = layout.pack(*fields) + body[layout.size:]
            reject(blob[:offset] + seal(blob[offset:offset+HEADER.size] + payload) + blob[end:])
    for rows in (ROWS[::-1], (ROWS[0], *ROWS), ((1, 6, 7, 0), *ROWS),
                 ((1, 6, DELETE, 2), *ROWS), (*ROWS, (4, 0, VALUE, 0))):
        reject(encode(rows, (1,)))


# A verified run through position 5 and one independently required transaction
# at 6, with two effects followed by a commit. This is a finite wire example.
EFFECT, COMMIT = 4, 5
PART = Struct(">BBBBBB")  # epoch, previous cut, transaction, ordinal, key, value
EXTENT = OVERHEAD + PART.size


def recover_suffix(run, journal, required, *, trust_length=False):
    image = dict(scan(validate(run), 5, 0, 256))
    if required == 5 or (trust_length and len(journal) < 3 * EXTENT):
        return image
    require(required == 6 and len(journal) == 3 * EXTENT)
    parts = []
    for ordinal, kind in enumerate((EFFECT, EFFECT, COMMIT)):
        fields = PART.unpack(read(journal, kind, ordinal * EXTENT, EXTENT))
        require(fields[:4] == (7, 5, required, ordinal))
        parts.append(fields[4:])
    first, second, keys = parts
    require(first[0] != second[0] and keys == (first[0], second[0]))
    image.update((key, bytes([value])) for key, value in (first, second))
    return image


def journal_cases(run):
    a = frame(EFFECT, 0, PART.pack(7, 5, 6, 0, 1, 42))
    b = frame(EFFECT, EXTENT, PART.pack(7, 5, 6, 1, 3, 43))
    end = frame(COMMIT, 2 * EXTENT, PART.pack(7, 5, 6, 2, 1, 3))
    complete = a + b + end
    expected = {1: b"*", 2: b"", 3: b"+"}
    for _ in range(2):
        require(recover_suffix(run, complete, 6) == expected)
    require(recover_suffix(run, a + b, 5) == SNAPSHOTS[5])
    bad = [complete[:i] for i in range(len(complete))]
    bad.extend([b + end, a + end, b + a + end, a + a + b + end, a + a + end,
                a + b + end[:-1] + bytes([end[-1] ^ 1])])
    for fields in [(8, 5, 6, 1, 3, 43), (7, 4, 6, 1, 3, 43), (7, 5, 7, 1, 3, 43),
                   (7, 5, 6, 0, 3, 43), (7, 5, 6, 1, 1, 43), (7, 5, 6, 1, 2, 43)]:
        bad.append(a + frame(EFFECT, EXTENT, PART.pack(*fields)) + end)
    for damaged in bad:
        try:
            recover_suffix(run, damaged, 6)
        except InvalidRecord:
            continue
        raise AssertionError("accepted damage inside required suffix")
    if recover_suffix(run, a + end, 6, trust_length=True) != SNAPSHOTS[5]:
        raise AssertionError("missing witness for silent fallback to checkpoint")
    print(f"Journal: {len(bad)} required suffix faults rejected, silent fallback exposed.")


if __name__ == "__main__":
    golden = bytes.fromhex(Path(__file__).with_name("vectors").joinpath("run.hex").read_text())
    require(encode(ROWS, (2, 4)) == golden)
    validate(golden)
    faults(golden)
    journal_cases(golden)
    compacted = tuple(r for r in ROWS if r[:2] != (1, 2))
    # Losing a tombstone would expose the older NULL at v4.
    try:
        compare(tuple(r for r in compacted if r[2] != DELETE))
    except AssertionError as error:
        if error.args[0][1] != 4:
            raise
    else:
        raise AssertionError("tombstone removal must fail")
    print(f"Matched {compare(ROWS) + compare(compacted)} retained range scans, "
          f"rejected {len(golden)} partial files and {8*len(golden)} bit flips.")
