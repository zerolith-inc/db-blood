"""Logical write accounting, bounded reference revision 1."""
from dataclasses import dataclass
from itertools import permutations
from pathlib import Path
from struct import pack


@dataclass(frozen=True)
class Effect:
    operation: str
    object_id: int
    key: str
    fields: tuple = ()
    changed_key: str | None = None


def row(note, key="a"):
    return (("t", key), ("i", -1), ("t", note))


TABLE = 0x01020304
EFFECTS = {
    "insert_null": Effect("I", TABLE, "a", row(None)),
    "insert_empty": Effect("I", TABLE, "a", row("")),
    "insert_utf8": Effect("I", TABLE, "a", row("雪")),
    "other_object": Effect("I", TABLE + 1, "a", row("雪")),
    "update_equal": Effect("U", TABLE, "a", row("雪")),
    "move_key": Effect("U", TABLE, "a", row("", "雪"), "雪"),
    "delete": Effect("D", TABLE, "a"),
    "catalog": Effect("C", 2, "name", (("t", "items"),)),
    "sequence": Effect("S", 3, "last", (("b", 42),)),
}


def frame(data):
    return pack(">H", len(data)) + data


def field(kind, value, fault):
    tag = kind.encode("ascii")
    if value is None:
        return tag + (b"\x01\x00\x00" if fault == "NULL as empty" else b"\x00")
    data = value.encode() if kind == "t" else pack({"i": ">i", "b": ">q"}[kind], value)
    return tag + b"\x01" + frame(data)


def encode(effect, fault):
    header = pack(">BcI", 1, effect.operation.encode("ascii"), effect.object_id)
    record = header + frame(effect.key.encode())
    if effect.operation == "D":
        return record
    if effect.operation == "U":
        new = None if fault == "omit key move" else effect.changed_key
        record += b"\x00" if new is None else b"\x01" + frame(new.encode())
    return record + pack("B", len(effect.fields)) + b"".join(
        field(kind, value, fault) for kind, value in effect.fields)


def total(charges):
    return sum(r for r, _ in charges), sum(b for _, b in charges)


class Budget:
    """One transaction, one savepoint level, and independent durable allocations."""

    def __init__(self, rows, byte_limit, fault):
        self.limit = rows, byte_limit
        self.fault = fault
        self.spent = []
        self.frames = [[]]

    def reserved(self):
        return [charge for frame in self.frames for charge in frame]

    def counters(self):
        return total(self.spent), total(self.reserved())

    def reserve(self, effect, independent=False):
        cost = int(effect.operation in ("I", "U", "D")), len(encode(effect, self.fault))
        held = [] if self.fault == "ignore held" else self.reserved()
        rows, size = total(self.spent + held + [cost])
        if self.fault == "ignore earlier rows":
            rows = cost[0]
        if self.fault == "ignore spent":
            rows, size = total(held + [cost])
        if self.fault == "either ledger":
            rows, size = total((held or self.spent) + [cost])
        if rows > self.limit[0] or size > self.limit[1]:
            return "53400"
        if self.fault == "reject equality" and size == self.limit[1]:
            return "53400"
        # Independent grant and durable charge are atomic in this example.
        if independent:
            self.spent.append(cost)
        else:
            self.frames[-1].append(cost)
        return "ok"

    def savepoint(self):
        self.frames.append([])

    def rollback_to(self):
        self.frames[-1].clear()
        if self.fault == "refund sequence":
            self.spent.clear()

    def release(self):
        child = self.frames.pop()
        if self.fault != "discard on release":
            self.frames[-1].extend(child)

    def finish(self, commit):
        if commit:
            self.spent.extend(self.reserved())
        self.frames.clear()


class Mismatch(AssertionError):
    pass


def expect(trace, actual, expected):
    if actual != expected:
        raise Mismatch(trace, actual, expected)


ZERO = (0, 0)


def boundaries(fault):
    lines = Path(__file__).with_name("vectors").joinpath("logical_meter.tsv").read_text().splitlines()
    vectors = [line.split("\t") for line in lines]
    expect("vector names", [v[0] for v in vectors], list(EFFECTS))
    for name, row_count, length, hex_bytes in vectors:
        effect = EFFECTS[name]
        record = encode(effect, fault)
        rows, size = int(row_count), int(length)
        expect(f"bytes {name}", record, bytes.fromhex(hex_bytes))
        expect(f"length {name}", len(record), size)
        for offset in (-1, 0, 1):
            budget = Budget(rows, size + offset, fault)
            reply = budget.reserve(effect, independent=effect.operation == "S")
            expect(f"admit {name} {offset}", reply, "53400" if offset < 0 else "ok")
            cost = ZERO if offset < 0 else (rows, size)
            wanted = (cost, ZERO) if name == "sequence" else (ZERO, cost)
            expect(f"held {name} {offset}", budget.counters(), wanted)
            budget.finish(commit=offset >= 0)
            expect(f"spent {name} {offset}", budget.counters(), (cost, ZERO))
        if rows:
            budget = Budget(0, size + 1, fault)
            expect("row limit", budget.reserve(effect), "53400")
            expect("no partial byte grant", budget.counters(), (ZERO, ZERO))


def schedules(fault):
    for limit, commit in [(84, False), (85, False), (85, True)]:
        budget = Budget(2, limit, fault)
        expect("parent", budget.reserve(EFFECTS["insert_null"]), "ok")
        budget.savepoint()
        expect("child", budget.reserve(EFFECTS["move_key"]), "ok")
        expect("both frames", budget.counters(), (ZERO, (2, 60)))
        result = budget.reserve(EFFECTS["sequence"], independent=True)
        expect("sequence against held bytes", result, "53400" if limit == 84 else "ok")
        spent = ZERO if limit == 84 else (0, 25)
        expect("separate charge", budget.counters(), (spent, (2, 60)))
        budget.rollback_to()
        expect("rollback to", budget.counters(), (spent, (1, 25)))
        expect("reuse savepoint", budget.reserve(EFFECTS["delete"]), "ok")
        budget.release()
        expect("release", budget.counters(), (spent, (2, 34)))
        budget.finish(commit)
        expect("outer decision", budget.counters(), ((2, 59) if commit else spent, ZERO))

    budget = Budget(2, 62, fault)
    for _ in range(2):
        expect("equal update", budget.reserve(EFFECTS["update_equal"]), "ok")
    budget.finish(True)
    expect("two applied mutations", budget.counters(), ((2, 62), ZERO))

    for limit, first, second, counters in [
        (100, "insert_null", "move_key", (ZERO, (1, 25))),
        (25, "sequence", "insert_null", ((0, 25), ZERO)),
    ]:
        budget = Budget(1, limit, fault)
        expect(first, budget.reserve(EFFECTS[first], independent=first == "sequence"), "ok")
        expect(f"before {second}", budget.counters(), counters)
        expect(f"{second} after {first}", budget.reserve(EFFECTS[second]), "53400")
        expect(f"refused {second}", budget.counters(), counters)


def combined(fault):
    # Independent vector costs, all arrival orders. Verify every intermediate
    # snapshot, including totals left unchanged by a refused third request.
    vectors = {"insert_null": (1, 25), "sequence": (0, 25), "delete": (1, 9)}
    for order in permutations(vectors):
        for limit in (50, 58, 59, 60):
            budget = Budget(2, limit, fault)
            accepted = {}
            for op in order:
                fits = sum(b for _, b in accepted.values()) + vectors[op][1] <= limit
                answer = budget.reserve(EFFECTS[op], independent=op == "sequence")
                expect("combined ledgers", answer, "ok" if fits else "53400")
                if fits:
                    accepted[op] = vectors[op]
                spent = accepted.get("sequence", ZERO)
                reserved = [cost for name, cost in accepted.items() if name != "sequence"]
                expect("combined balances", budget.counters(), (spent, total(reserved)))


def check(fault=None):
    boundaries(fault)
    schedules(fault)
    combined(fault)


if __name__ == "__main__":
    check()
    for mutation, witness in [
        ("NULL as empty", "bytes insert_null"),
        ("omit key move", "bytes move_key"),
        ("reject equality", "admit insert_null 0"),
        ("ignore held", "sequence against held bytes"),
        ("refund sequence", "rollback to"),
        ("discard on release", "release"),
        ("ignore earlier rows", "move_key after insert_null"),
        ("ignore spent", "insert_null after sequence"),
        ("either ledger", "combined ledgers"),
    ]:
        try:
            check(mutation)
        except Mismatch as error:
            if error.args[0] != witness:
                raise
            print(f"Rejected {mutation} at {witness}")
        else:
            raise AssertionError(f"survived: {mutation}")
    print(f"Logical meter v1: {len(EFFECTS)} byte vectors, admission and savepoints passed.")
