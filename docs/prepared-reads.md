# Prepared point read verification

[Issue #200](https://github.com/zerolith-inc/db/issues/200) covers the execution of a bound point lookup. Bind and the portal stay on the reactor. Execute can lend the pinned reader to a worker, then Sync completes the implicit transaction. Run `blood test --engine native prepared_read_tests.blood` in the Nix shell. The two-consumer regression uses separate work queues so a single consumer cannot produce both replies. It accepts either completion order.

## Wire observations

These observations used PostgreSQL 18.7 and the Blood 0.0.28 release at `9c4aed06` over authenticated loopback TCP. Start with `items(k int PRIMARY KEY, v int)`, keys 0 through 127 and v = 3 × k. Parse `SELECT v FROM items WHERE k=$1` as q. Send Sync after each sequence unless it ends with Flush. Compare each server's own table OID. The [wire helpers](../formal/postgres/harness/wire.py) encode the frames and [the extended process suite](../formal/extended_process.py) checks portal controls.

| Input | Observations on both servers |
| --- | --- |
| Describe q, then 32 Bind / Describe portal / Execute sequences for keys 0–31, alternating text and binary input and switching output format every two executions | Parameter type 23, v from column 2, requested format, one row containing 3 × k, SELECT 1 and ReadyForQuery I |
| Bind 500, execute | SELECT 0, idle |
| Bind bad as text, execute | 22P02 at Bind, skip Execute, idle at Sync |
| Bind 1, Execute(1), Execute(0), Sync, Execute the same unnamed portal | Row 3, PortalSuspended, SELECT 0, idle, then 34000 and idle |
| Bind p to 1, Flush, update key 1 to 9 from another connection, Execute twice, then bind again | Row 3, SELECT 1, SELECT 0, idle. New binding returns 9. A deliberately stale expectation of 3 failed. |
| BEGIN, bind 2 as p, Execute(1), Sync, Execute(0), Sync, ROLLBACK | Row 6 and suspension, SELECT 0 on resume. Both Syncs report T. |
| Add an unrelated column, bind 2 again | Row 6, idle |
| Create alt.items containing (1, 42), set search_path to alt, public and bind 1 | Row 42, idle |
| RESET search_path, SET ROLE to an unprivileged role, bind and execute | 42501, idle. PostgreSQL also sent ParameterStatus on settings changes where Blood did not. |
| RESET ROLE, block Bind behind ACCESS EXCLUSIVE, cancel, then release the lock and retry | 57014, idle, then row 9 on retry |

## Measuring dispatch

Build each revision with `blood build --release -o target/zerolith`. Use a fresh table as above for each server. Save the following as `target/point.sql` and configure the standard libpq connection variables for that server.

```text
SELECT v FROM items WHERE k = :client_id \gset
\if :v != :client_id * 3
  \set bad 1 / 0
\endif
```

```sh
pgbench -n -M prepared -c 8 -j 4 -t 1000 -f target/point.sql
```

For dispatch counts, use a separate diagnostic build that prints `read_lane.turn` at shutdown after stopping the workers and before releasing the lane. Use one fresh process per run. With eight clients the prepared run dispatched 7,837 of 8,000 reads. In independent wire runs each client submitted 50 batches of 20 Bind/Execute/Sync sequences, alternating named and unnamed portals. The key was (client + 11 × batch + 7 × index) modulo 128. Text dispatched 7,998 and binary dispatched 7,972. Each of the 24,000 replies was checked on both the diagnostic and ordinary builds.

For timing, replace `-t 1000` with `-T 1 -l --random-seed=37`, adjust the client and thread counts below and use the ordinary builds. Divide each thread's change in the first field of `/proc/PID/task/TID/schedstat` by wall nanoseconds. Compute percentiles per run from the third pgbench log field. Reject failures, missing rows, incorrect values and transaction count mismatches.

## Timing diagnostics at `9c4aed06`

Seven alternating warmed orders (base, PG, candidate then reversed) per cell. Shared i5-12400, server affinity 0,2,4,6 and client affinity 8–11, loopback, local NVMe/ext4 with durability on (PG 18.7 fsync and synchronous_commit on). pgbench 18.7 `-M simple|prepared -n -T 1 -l --random-seed=37`, up to four threads, 128 rows, one autocommit `SELECT v FROM items WHERE k=:client_id` per transaction. Each transaction checked v = 3 × client_id and each trial checked all rows and transaction counts. The implementation and parent baseline used identical release flags.

Cells show median TPS [min–max] / median p95 / median p99 (µs). The last column is the median of the seven within-pair throughput changes. Load averages reached 50+ on 12 logical CPUs, and even the unchanged single-client Simple control varied widely. Treat these as contention diagnostics. **No speedup claim.**

| Protocol and clients | f0082055 | Candidate | PG 18.7 | Paired TPS change |
|---|---|---|---|---|
| prepared 1 | 827 [270–1,451] / 4,591 / 11,541 | 667 [339–1,723] / 4,384 / 10,228 | 1,392 [599–2,919] / 3,002 / 7,645 | 18.8 % |
| prepared 8 | 5,033 [1,413–8,856] / 4,996 / 8,934 | 4,524 [2,772–5,594] / 4,999 / 9,194 | 15,305 [8,727–46,669] / 2,020 / 5,573 | -21.5 % |
| prepared 32 | 6,940 [3,919–12,520] / 12,196 / 19,795 | 9,766 [6,759–13,002] / 7,284 / 13,530 | 75,806 [28,407–97,131] / 1,420 / 3,683 | 21.2 % |
| simple 1 | 344 [232–988] / 8,958 / 20,261 | 848 [406–1,613] / 4,892 / 9,363 | 745 [366–1,115] / 4,250 / 10,320 | 84.4 % |
| simple 8 | 3,943 [2,999–9,441] / 6,925 / 14,077 | 2,712 [1,076–9,030] / 10,326 / 24,954 | 7,843 [4,561–16,911] / 3,755 / 8,237 | -53.7 % |
| simple 32 | 13,156 [4,604–19,283] / 6,526 / 13,869 | 13,468 [9,727–21,381] / 7,047 / 15,499 | 25,252 [10,618–51,379] / 4,199 / 9,591 | 3.3 % |

At eight Prepared clients, median CPU percentages by TID from Linux per-thread schedstat were [28.13, 0, 0, 0, 0, 0, 0] on base and [23.98, 0, 0, 1.29, 1.45, 1.49, 1.33] on the candidate. All single-client Prepared runs stayed on the reactor. The eight-client median paired throughput change was negative. Recheck under controlled load before attributing any timing change to dispatch.

## Admission work per binding

A separate diagnostic at `9645b302` queued Execute(0) for 16 clients on the same 128-column table with no primary key. Warm the branch schedule, bind `SELECT id FROM t WHERE id=$1` on all clients, and call the parallel dispatcher before executing one fallback per turn. Instrument only the call to primary_column inside worker_point with one counted buffer clone, sampling std.perf.buffer_copies across each dispatch. The original dispatcher made 135 probes (16 + 15 + … + 2). The lone final Execute does not contend. Storing the structural decision at Bind reduced retry probes to zero. Each binding pays at most one schema pass for this check. The dispatcher still checks readiness, transaction state, credentials, target and cut at Execute. A native test revokes a grant or crosses its credential deadline after a successful Bind.
