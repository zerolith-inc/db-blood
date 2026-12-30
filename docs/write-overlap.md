# Local write overlap

During an asynchronous local WAL flush, the journal worker owns the only
append handle. The reactor may prepare up to 32 independent point UPDATEs
in the following group. Lock waiters and cancelled slots consume that
window too. The next group yields to normal admission before another
window can open. Readers use the last cut published by
`Database.finish_local`. Neither prepared changes nor a completed sync
advance that cut on their own.

Only a single autocommit Simple Query on a bounded integer table qualifies.
The filter must match the primary key and the assignment must leave it
unchanged. The ordinary executor handles the row lock and predicate recheck.
Sessions with work budgets or time grants, explicit transactions and tables
with additional indexes or foreign keys keep their existing scheduling.
The successor queue holds transaction IDs separately from the current
commit results. Promotion rechecks credentials and branch deadlines. A
cancel before submission releases the transaction. An uncertain predecessor
fences the writer and discards the successor. See [recovery](recovery-order.md)
for what may survive the crash.

## Reproduction and scope

In `pipeline_tests.blood`, keep A's journal detached, run B through the
reactor's frame admission, and read from a third session. On `f0082055`
B was refused until A finished. With overlap, B has a private row edit
before A can append. The third session sees both old values. The test
separately checks the two syncs, published versions and withheld replies.
The live Wave 7 test stops the actual sync and checks grouped completion
through sockets. In a separate run with that worker paused, a point
UPDATE on another row evaluated `v=1/0` and returned 22012 before release.
Then a pending increment of ten was cancelled on the same connection
(57014), which subsequently committed an increment of one. The two
reopens contained only the latter increment. The failure controls cover
both loss and survival of A.

Read workers skip frames already classified as UPDATEs. To measure the
cost of a failed grant, detach the journal, queue 4, 8 or 16 clients
running `UPDATE t SET v=1/0 WHERE k=1`, and give the read lane a pass
before servicing each client. Count successful frame decodes inside
`dispatch_read`. On `a8a93fbb` the read lane decoded 10, 36 and 136
updates respectively. With the read-only admission check the counts
were zero. Every client still received 22012 from the executor.

The following is a diagnostic for #203. All binaries used Blood 0.0.28
release on one shared i5-12400 with local NVMe/ext4, TCP loopback and
durability enabled. Servers ran on CPUs 0,2,4,6. PostgreSQL 18.7 used
fsync and synchronous_commit on. pgbench used CPUs 8–11 with at most four
threads and Simple mode. Each cell used a warm-up, then seven alternating
trials of 128 total transactions. Check all 128 integer counters after each
trial, including warm-up. The statement was
`UPDATE items SET v=v+1 WHERE k=:id` on `items(k int PRIMARY KEY, v int)`.
Use client ID, zero, or zero for even clients and client ID for odd clients.
Explicit trials wrap each statement in BEGIN and COMMIT.

The table gives medians of individual trial durations, TPS with range,
per-trial latency percentiles and server CPU time (10 ms resolution).
The last column comes from a separate 128-update syscall trace. One
fdatasync denotes one group. Each group also has two fsync calls.
The one-client cases all target key zero. The initial pipeline build
(`pipe`, SHA-256 `280f507866560329246cc2c5f597386eb9bebd015592d6842411099db035cf5b`)
predates the classifier cache and waiter accounting revisions. The
baseline is `f0082055`. PostgreSQL is listed as `pg`. The separate
[measurements on fad773cb](https://github.com/zerolith-inc/db/issues/203)
include the revised cache, waiter accounting and capacity retry. At 8
and 32 clients mixed throughput improved in six of seven pairs per
population. At 32 clients hot throughput fell in six of seven pairs.

| Clients | Keys | Commit | Engine | Seconds | TPS [min, max] | p95 / p99 ms | CPU ms | Updates/sync |
|---:|---|---|---|---:|---:|---:|---:|---:|
| 1 | one | implicit | base | 2.997 | 43 [35, 47] | 33.0 / 44.0 | 130 | 1.00 |
| 1 | one | implicit | pipe | 3.276 | 39 [33, 48] | 33.0 / 52.6 | 130 | 1.00 |
| 1 | one | implicit | pg | 0.533 | 240 [169, 419] | 6.7 / 11.8 | – | – |
| 1 | one | explicit | base | 2.608 | 49 [38, 51] | 27.0 / 35.8 | 110 | 1.00 |
| 1 | one | explicit | pipe | 2.623 | 49 [39, 74] | 27.5 / 32.6 | 120 | 1.00 |
| 1 | one | explicit | pg | 0.415 | 308 [204, 445] | 5.9 / 8.1 | – | – |
| 8 | disjoint | implicit | base | 0.709 | 181 [103, 285] | 65.2 / 68.2 | 40 | 8.00 |
| 8 | disjoint | implicit | pipe | 0.627 | 204 [166, 330] | 64.0 / 66.9 | 40 | 7.11 |
| 8 | disjoint | implicit | pg | 0.138 | 925 [484, 1421] | 14.9 / 15.2 | – | – |
| 8 | disjoint | explicit | base | 1.724 | 74 [52, 87] | 184.2 / 200.2 | 80 | 7.53 |
| 8 | disjoint | explicit | pipe | 1.736 | 74 [58, 88] | 164.8 / 183.1 | 100 | 3.56 |
| 8 | disjoint | explicit | pg | 0.203 | 630 [289, 775] | 26.9 / 47.0 | – | – |
| 8 | hot | implicit | base | 3.152 | 41 [37, 53] | 267.1 / 278.1 | 160 | 1.00 |
| 8 | hot | implicit | pipe | 3.379 | 38 [37, 47] | 271.0 / 286.0 | 170 | 1.00 |
| 8 | hot | implicit | pg | 0.393 | 326 [227, 391] | 50.3 / 67.6 | – | – |
| 8 | hot | explicit | base | 2.096 | 61 [46, 99] | 189.6 / 212.2 | 180 | 1.00 |
| 8 | hot | explicit | pipe | 2.372 | 54 [41, 116] | 228.3 / 268.1 | 170 | 1.00 |
| 8 | hot | explicit | pg | 0.490 | 261 [212, 815] | 65.0 / 87.0 | – | – |
| 8 | mixed | implicit | base | 1.860 | 69 [60, 83] | 156.9 / 193.2 | 90 | 1.47 |
| 8 | mixed | implicit | pipe | 1.987 | 64 [59, 72] | 206.4 / 253.8 | 100 | 1.60 |
| 8 | mixed | implicit | pg | 0.259 | 494 [405, 674] | 29.9 / 39.0 | – | – |
| 8 | mixed | explicit | base | 2.316 | 55 [47, 66] | 204.7 / 230.9 | 120 | 1.71 |
| 8 | mixed | explicit | pipe | 2.571 | 50 [42, 57] | 236.9 / 260.2 | 120 | 1.39 |
| 8 | mixed | explicit | pg | 0.371 | 345 [285, 433] | 36.0 / 54.4 | – | – |
| 32 | disjoint | implicit | base | 0.162 | 791 [565, 1029] | 50.5 / 50.7 | 20 | 32.00 |
| 32 | disjoint | implicit | pipe | 0.133 | 962 [543, 1255] | 40.0 / 40.0 | 20 | 32.00 |
| 32 | disjoint | implicit | pg | 0.101 | 1267 [937, 1930] | 35.5 / 44.3 | – | – |
| 32 | disjoint | explicit | base | 1.289 | 99 [59, 224] | 487.1 / 551.2 | 60 | 7.11 |
| 32 | disjoint | explicit | pipe | 1.127 | 114 [59, 313] | 376.5 / 382.8 | 60 | 32.00 |
| 32 | disjoint | explicit | pg | 0.087 | 1473 [820, 2005] | 33.9 / 41.1 | – | – |
| 32 | hot | implicit | base | 3.311 | 39 [36, 43] | 994.0 / 1015.2 | 140 | 1.00 |
| 32 | hot | implicit | pipe | 3.218 | 40 [33, 42] | 897.2 / 907.2 | 160 | 1.00 |
| 32 | hot | implicit | pg | 0.447 | 287 [215, 331] | 221.8 / 304.2 | – | – |
| 32 | hot | explicit | base | 3.044 | 42 [30, 47] | 841.2 / 853.1 | 150 | 1.00 |
| 32 | hot | explicit | pipe | 3.368 | 38 [35, 50] | 876.9 / 903.7 | 160 | 1.00 |
| 32 | hot | explicit | pg | 0.491 | 261 [230, 332] | 258.8 / 320.3 | – | – |
| 32 | mixed | implicit | base | 2.152 | 59 [52, 81] | 682.7 / 722.2 | 80 | 1.62 |
| 32 | mixed | implicit | pipe | 1.752 | 73 [63, 86] | 450.4 / 541.6 | 90 | 1.88 |
| 32 | mixed | implicit | pg | 0.261 | 491 [373, 692] | 105.2 / 164.1 | – | – |
| 32 | mixed | explicit | base | 2.557 | 50 [45, 61] | 950.6 / 1066.8 | 120 | 2.00 |
| 32 | mixed | explicit | pipe | 2.374 | 54 [38, 60] | 988.5 / 1057.3 | 120 | 2.00 |
| 32 | mixed | explicit | pg | 0.345 | 371 [254, 450] | 133.5 / 174.5 | – | – |

## Wait and fill

A separate autocommit trace compared the baseline to `8ac52809` with
the classifier cache. Sum the elapsed durations of fdatasync and fsync
from strace -f -ttt -T for each trial. The mean client wait covers the
entire request including service and network time. It is not a lock timer.

| Clients | Keys | Build | Sync wait ms total | Mean request ms | WAL syncs | Updates/sync |
|---:|---|---|---:|---:|---:|---:|
| 8 | disjoint | base | 418.6 | 29.7 | 17 | 7.53 |
| 8 | disjoint | 8ac52809 | 382.4 | 27.6 | 17 | 7.53 |
| 8 | hot | base | 3171.2 | 218.7 | 128 | 1.00 |
| 8 | hot | 8ac52809 | 2321.8 | 169.4 | 128 | 1.00 |
| 8 | mixed | base | 974.6 | 61.0 | 87 | 1.47 |
| 8 | mixed | 8ac52809 | 894.1 | 47.9 | 80 | 1.60 |
| 32 | disjoint | base | 53.3 | 19.7 | 4 | 32.00 |
| 32 | disjoint | 8ac52809 | 42.3 | 17.7 | 4 | 32.00 |
| 32 | hot | base | 2608.2 | 704.5 | 128 | 1.00 |
| 32 | hot | 8ac52809 | 2435.2 | 659.6 | 128 | 1.00 |
| 32 | mixed | base | 1241.0 | 324.9 | 77 | 1.66 |
| 32 | mixed | 8ac52809 | 1096.2 | 207.0 | 68 | 1.88 |

Disjoint autocommit medians rose at 8 and 32 clients. The eight-client
mixed run had worse tails and a lower median TPS. Every hot-key update
still required its own sync. Storage wait and group fill varied even on
the explicit control path. The measurements do not establish a general
speedup. The deterministic result is the extra work completed during a
held sync, with publication and responses still ordered.
