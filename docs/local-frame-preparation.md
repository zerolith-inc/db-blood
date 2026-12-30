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
the scoped encoder.

## Executable controls

Run the following in the development shell.

```sh
BLOOD_THREADS=4 blood test --engine native pkg/branches/parallel_frames_tests.blood pkg/transactions/parallel_commit_tests.blood
BLOOD_THREADS=1 blood test --release pkg/branches/parallel_frames_tests.blood pkg/transactions/parallel_commit_tests.blood
```

The overlap test requests two lanes on the real task pool. Two builders
must arrive before either proceeds. The first waits for the second to
encode its record. Latches have deadlines so a serial loop cannot hang
the test. The first attempt injects a worker error after encoding both
slots. This exercises rejection before journal transfer without allocating
a gigabyte for an oversized entry. A retry on the same database must
yield the serial bytes and ordered version sequence. The ordinary tests
also exercise the unmodified pool width.

The transaction test queues two 64-key writes under real row locks. It
observes the scheduler width request after group admission, checks that
a competing lock waits, then stages an independent budgeted successor.
An uncertain result fences the owner and refunds the successor. Crash
before append and crash after sync are separate controls. Two recoveries
must show zero or both predecessor writes respectively, never the
successor or its charge. Forcing the serial path for every group on
`21e8cefa` passed all three original frame tests. The same mutation
fails both new controls.

## Server measurements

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

The following separate recheck compares the revised scheduler on
`fad773cb` (window), the scoped builder on `363825d0` (finalframes) and
PostgreSQL 18.7 (pg). Local durability, fsync and synchronous_commit
were enabled on the same NVMe/ext4 host. Pin the server to CPU 0 or CPUs
0,2,4,6 with matching Blood thread counts. Run pgbench on CPUs 8–11
with up to four threads over loopback TCP. Use Simple autocommit on
2,048 rows with integer primary key k, integer v and bucket = floor(k/64).
Each transaction executes `UPDATE items SET v=v+1 WHERE bucket=:id`
using the client ID for disjoint groups and zero for a hot group.
At one client both select zero. Reconcile every counter after each run.

Each cell has a warm-up then seven alternating triples of 32 transactions.
Use pgbench `--max-tries=50` for every engine and PostgreSQL
`deadlock_timeout=20ms`. No transaction failed. Report trial medians,
TPS range, nearest-rank latency percentiles and server CPU time with
10 ms resolution. The final column measures mean group size at WAL
submission in a separate syscall trace (transactions divided by data
syncs). This is the encoder's input queue depth per group. The worker
limit is four. Client backlog and instantaneous worker occupancy were
not sampled. Shared-counter admission can still rebuild tentative
prefixes. A rejected slot may leave other workers encoding the remainder
of the bounded group before the ordered join.

### 4 cores

| Clients | Keys | Commit | Engine | Seconds | TPS [min, max] | p95 / p99 ms | CPU ms | Transactions/sync |
|---:|---|---|---|---:|---:|---:|---:|---:|
| 1 | one | implicit | window | 0.712 | 45 [22, 60] | 31.6 / 40.9 | 90 | 1.00 |
| 1 | one | implicit | finalframes | 0.738 | 43 [32, 57] | 28.1 / 37.7 | 90 | 1.00 |
| 1 | one | implicit | pg | 0.104 | 308 [256, 357] | 5.3 / 6.0 | – | – |
| 8 | disjoint | implicit | window | 0.153 | 209 [186, 221] | 42.3 / 42.3 | 70 | 8.00 |
| 8 | disjoint | implicit | finalframes | 0.155 | 206 [155, 246] | 53.0 / 53.0 | 70 | 8.00 |
| 8 | disjoint | implicit | pg | 0.034 | 953 [817, 1557] | 12.2 / 12.6 | – | – |
| 8 | hot | implicit | window | 0.777 | 41 [37, 46] | 255.0 / 260.0 | 130 | 1.00 |
| 8 | hot | implicit | finalframes | 0.699 | 46 [30, 50] | 221.0 / 227.3 | 130 | 1.00 |
| 8 | hot | implicit | pg | 0.112 | 286 [76, 330] | 50.5 / 59.6 | – | – |
| 32 | disjoint | implicit | window | 0.094 | 340 [287, 374] | 94.0 / 94.0 | 70 | 32.00 |
| 32 | disjoint | implicit | finalframes | 0.097 | 331 [177, 386] | 96.4 / 96.4 | 70 | 32.00 |
| 32 | disjoint | implicit | pg | 0.040 | 806 [450, 969] | 39.0 / 39.0 | – | – |
| 32 | hot | implicit | window | 0.544 | 59 [35, 72] | 515.8 / 543.5 | 90 | 1.00 |
| 32 | hot | implicit | finalframes | 0.479 | 67 [40, 83] | 465.9 / 478.9 | 90 | 1.00 |
| 32 | hot | implicit | pg | 0.109 | 293 [210, 407] | 105.3 / 108.8 | – | – |

Total retries across all trials for each engine were window 0, finalframes 0, pg 16.

### 1 core

| Clients | Keys | Commit | Engine | Seconds | TPS [min, max] | p95 / p99 ms | CPU ms | Transactions/sync |
|---:|---|---|---|---:|---:|---:|---:|---:|
| 1 | one | implicit | window | 0.635 | 50 [49, 56] | 24.6 / 25.3 | 70 | 1.00 |
| 1 | one | implicit | finalframes | 0.644 | 50 [42, 52] | 24.4 / 28.9 | 60 | 1.00 |
| 1 | one | implicit | pg | 0.102 | 314 [209, 389] | 4.6 / 4.9 | – | – |
| 8 | disjoint | implicit | window | 0.111 | 290 [276, 337] | 28.7 / 28.7 | 40 | 8.00 |
| 8 | disjoint | implicit | finalframes | 0.112 | 285 [281, 315] | 29.4 / 29.5 | 40 | 8.00 |
| 8 | disjoint | implicit | pg | 0.028 | 1127 [1090, 1183] | 9.3 / 9.5 | – | – |
| 8 | hot | implicit | window | 0.653 | 49 [46, 58] | 200.1 / 220.4 | 80 | 1.00 |
| 8 | hot | implicit | finalframes | 0.661 | 48 [43, 76] | 210.5 / 232.5 | 80 | 1.00 |
| 8 | hot | implicit | pg | 0.103 | 310 [242, 366] | 46.0 / 50.7 | – | – |
| 32 | disjoint | implicit | window | 0.058 | 555 [360, 566] | 57.6 / 57.6 | 40 | 32.00 |
| 32 | disjoint | implicit | finalframes | 0.062 | 517 [398, 535] | 61.8 / 61.8 | 40 | 32.00 |
| 32 | disjoint | implicit | pg | 0.042 | 768 [715, 1187] | 31.6 / 41.6 | – | – |
| 32 | hot | implicit | window | 0.658 | 49 [46, 53] | 638.0 / 658.1 | 70 | 1.00 |
| 32 | hot | implicit | finalframes | 0.641 | 50 [48, 77] | 620.4 / 640.9 | 70 | 1.00 |
| 32 | hot | implicit | pg | 0.119 | 268 [251, 320] | 116.1 / 119.1 | – | – |

Total retries across all trials for each engine were window 0, finalframes 0, pg 3.

As a separate protocol control on `21e8cefa`, eight clients each
incremented one row 16 times on a 128-row table. Simple, Extended and
Prepared each took 16 WAL data syncs on disjoint keys and 128 on a
single key. There were two additional fsync calls per group. All
counters matched. Point writes retain serial encoding.
