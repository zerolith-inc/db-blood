# Local frame preparation

The reactor assigns the publication time and a contiguous range of
versions under the database borrow. The transaction owner has already
checked locks, predicates, isolation, credentials and budgets. The database
validates the live branches, actors and cumulative charges in order.
Each worker can now sort and coalesce a private edit and encode its record
using the assigned version. Workers borrow the immutable write slice and
the published catalog to resolve references to wide values. They own
neither the database nor the journal.

At least two writes with 64 or more changes each and at least two scheduler
lanes are needed. A group uses at most four scoped workers. The group
itself is the queue. There is no extra channel or persistent backlog.
The join returns results in input order. An encoding error discards the
whole result before append. WAL space admission, checksum chaining and
journal transfer stay ordered. Publication still follows the
[local overlap rules](write-overlap.md). No replicated path uses this pool.

## Measurements for #206

The [issue](https://github.com/zerolith-inc/db/issues/206) records every
server population and the measurement settings. The CPU control on
`1856ea1d` after integrating shared wide values uses eight independent
writes, reverse-order keys, 48-byte values,
Blood 0.0.28 release and a shared i5-12400. Alternate serial and scoped
construction for seven measured pairs after one warm-up pair. Each trial
constructs `16,384 / changes_per_write` groups.
Times are median microseconds per group with observed ranges.

| Changes per write | One core, serial | One core, local | Four cores, serial | Four cores, local |
|---:|---:|---:|---:|---:|
| 64 | 104 [94–171] | 157 [94–171] | 100 [98–123] | 77 [70–91] |
| 256 | 602 [549–859] | 553 [504–750] | 524 [516–642] | 348 [326–478] |
| 1,024 | 3,642 [3,180–4,172] | 3,715 [3,181–4,230] | 2,822 [2,462–4,108] | 2,188 [1,531–2,338] |

Both one-core paths run the serial loop. All 21 four-core pairs favored
the scoped encoder. In a separate release probe, a two-arrival barrier
preceded encoding and slot zero waited for slot one to finish. The byte
comparison, replay of every cut and failed-slot controls passed with
this forced overlap.

The worker gain did not translate into a reliable server throughput gain.
In the initial four-core disjoint 64-row UPDATE runs, median TPS fell from
173 to 143 at eight clients and from 336 to 325 at 32. Median p99 went
from 54.7 to 70.7 ms and from 95.2 to 98.2 ms respectively. A separate
run on `363825d0` after the waiter fix showed median paired TPS changes
of −3.4% and +0.8% at eight and 32 clients. A single
key still permits only one ready commit. Point updates use the serial
encoder. These short runs include SQL work, scheduling and durable I/O.
They give no reason to partition lock state or move predicate, unique or
foreign-key checks outside their transaction.
