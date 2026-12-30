# Local frame preparation

The reactor assigns the publication time and a contiguous range of
versions under the database borrow. The transaction owner has already
checked locks, predicates, isolation, credentials and budgets. The database
validates the live branches, actors and cumulative charges in order.
Each worker can now sort and coalesce a private edit and encode its record
using the assigned version. Workers borrow the immutable write slice and the published catalog to
resolve references to wide values.
They own neither the database nor the journal.

At least two writes with 64 or more changes each and at least two scheduler
lanes are needed. A group uses at most four scoped workers. The group
itself is the queue. There is no extra channel or persistent backlog.
The join returns results in input order. An encoding error discards the
whole result before append. WAL space admission, checksum chaining and
journal transfer stay ordered. Publication still follows the
[local overlap rules](write-overlap.md). No replicated path uses this pool.

## Measurements for #206

The [issue](https://github.com/zerolith-inc/db/issues/206) records every
server population and the measurement settings. The following CPU control
uses eight independent writes, reverse-order keys, 48-byte values,
Blood 0.0.28 release and a shared i5-12400. Alternate serial and scoped
construction for seven measured pairs after one warm-up pair. Each trial
constructs `16,384 / changes_per_write` groups.
Times are median microseconds per group with observed ranges.

| Changes per write | One core, serial | One core, local | Four cores, serial | Four cores, local |
|---:|---:|---:|---:|---:|
| 64 | 140 [114–152] | 128 [108–188] | 150 [114–172] | 94 [83–102] |
| 256 | 796 [721–832] | 819 [691–1076] | 609 [577–812] | 386 [339–428] |
| 1,024 | 3,223 [2,759–3,885] | 3,138 [2,869–3,595] | 3,386 [2,856–4,018] | 1,762 [1,411–2,283] |

Both one-core paths run the serial loop. All 21 four-core pairs favored
the scoped encoder. In a separate release probe, a two-arrival barrier
preceded encoding and slot zero waited for slot one to finish. The byte
comparison, replay of every cut and failed-slot controls passed with
this forced overlap.

The worker gain did not translate into a reliable server throughput gain.
On the four-core disjoint 64-row UPDATE workload, median TPS fell from
173 to 143 at eight clients and from 336 to 325 at 32. Median p99 went
from 54.7 to 70.7 ms and from 95.2 to 98.2 ms respectively. A single
key still permits only one ready commit. Point updates use the serial
encoder. These short runs include SQL work, scheduling and durable I/O.
They give no reason to partition lock state or move predicate, unique or
foreign-key checks outside their transaction.
