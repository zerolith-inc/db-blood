"""Single-key real-time order. A missing reply closes only at known quiescence.

Intervals list writes first (unique values 1, 2, ...), then reads. None is
the initial value. Even a retry is a separate invocation. Elections neither
reset the register nor constrain already issued, delayed replies.
"""
from collections import defaultdict
from itertools import permutations, product


def observations(intervals, outcomes):
    """Try all serial orders respecting real time, committing each lost write at most once."""
    choices = {"ack": [True], "abort": [False], "lost": [True, False]}
    writes = len(outcomes)
    for order in permutations(range(len(intervals))):
        latest_start = 0
        for i in order:
            start, stop = intervals[i]
            if stop < latest_start:
                break
            latest_start = max(latest_start, start)
        else:
            for commit in product(*(choices[x] for x in outcomes)):
                value = None
                reads = [None] * (len(order) - writes)
                for i in order:
                    if i >= writes:
                        reads[i - writes] = value
                    elif commit[i]:
                        value = i + 1
                yield tuple(reads)


def cases():
    # The six fixed histories from Rust reject_invalid_histories.
    w, overlap, after, later = (1, 4), (2, 3), (5, 6), (7, 8)
    examples = [
        ((w, overlap), ("ack",), (None,), True),
        ((w, after), ("ack",), (None,), False),
        ((w, after), ("abort",), (1,), False),
        ((w, after), ("lost",), (None,), True),
        ((w, after), ("lost",), (1,), True),
        ((w, after, later), ("lost",), (1, None), False),
        # Election between 6 and 7. A failed retry leaves the witnessed write intact.
        ((w, later, after, (9, 10)), ("lost", "abort"), (1, 1), True),
        ((w, later, after, (9, 10)), ("lost", "abort"), (1, None), False),
        # A successful retry supersedes the original across a second election at 8..9.
        ((w, later, after, (9, 10)), ("lost", "ack"), (1, 2), True),
        ((w, later, after, (9, 10)), ("lost", "ack"), (1, 1), False),
        # The old reply can arrive last. A read already saw 1 before write 2.
        (((1, 9), (4, 5), (2, 3), (6, 7)), ("ack", "ack"), (1, 2), True),
        (((1, 9), (4, 5), (2, 3), (6, 7)), ("ack", "ack"), (1, 1), False),
    ]
    for intervals, outcomes, reads, allowed in examples:
        if (reads in observations(intervals, outcomes)) != allowed:
            raise AssertionError((intervals, outcomes, reads, allowed))
    return len(examples)


def schedules():
    """Independently interleave call, effect and return for four labelled operations."""
    orders = defaultdict(set)
    phases = [0] * 4
    times = [0] * 8

    def visit(clock, effects):
        if clock == 8:
            orders[tuple(zip(times[::2], times[1::2]))].add(effects)
            return
        for i, phase in enumerate(phases):
            if phase == 3:
                continue
            phases[i] += 1
            if phase == 1:
                visit(clock, effects + (i,))
            else:
                times[2 * i + phase // 2] = clock
                visit(clock + 1, effects)
            phases[i] -= 1

    visit(0, ())
    return orders


def expected_reads(orders, outcomes):
    for effects in product(("ack", "abort"), repeat=2):
        if any(x not in (effect, "lost") for x, effect in zip(outcomes, effects)):
            continue
        for order in orders:
            # Search backwards from each read for its last effective predecessor.
            def read(r):
                for i in reversed(order[:order.index(r)]):
                    if i < 2 and effects[i] == "ack":
                        return i + 1
                return None

            yield read(2), read(3)


def main():
    fixed = cases()
    histories = schedules()
    if len(histories) != 2520:  # 8! / 2^4
        raise AssertionError(len(histories))
    count = 0
    for intervals, orders in histories.items():
        for outcomes in product(("ack", "abort", "lost"), repeat=2):
            expected = set(expected_reads(orders, outcomes))
            actual = set(observations(intervals, outcomes))
            if actual != expected:
                raise AssertionError((intervals, outcomes, actual, expected))
            count += 1
    print(f"Register: {fixed} fixed histories, {count} interval/outcome combinations")


if __name__ == "__main__":
    main()
