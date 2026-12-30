# Socket work during parallel reads

[Issue #204](https://github.com/zerolith-inc/db/issues/204) separates socket work from [admission](https://github.com/zerolith-inc/db/pull/209) and [snapshot lifetime](https://github.com/zerolith-inc/db/pull/215). This experiment isolates socket work. See [the full comparison](read-scaling.md) for the final socket fixes and the combined build, with and without a writer. The primary outcome is reactor CPU per verified query. Report end-to-end tails and memory alongside it.

## Ownership and limits

One listener keeps branch admission, sessions, cancellation, TLS and descriptor lifetime together. A sharded listener with independent grant queues could reward spreading connections across shards. Hand off one nonblocking write per completed plaintext reply in a group, after the engine has finalized the response. A single batch in flight caps the loan at 64 descriptors. Retain partial writes on the existing writable path. Never wait for sender capacity or transfer ownership of a descriptor close. A group containing only one ready result stays inline even when a separate scan is outstanding.

Run the native tests in the Nix shell with `blood test --engine native read_socket_tests.blood`. The socket test stops a concurrent sender during its first write. The reactor handles cancellation and peer loss before the sender resumes. It checks partial delivery, backpressure, failure and descriptor lifetime. Two negative controls at `7c31045b` reproduced repeated readiness after abandoning a committing socket and a queued singleton behind an outstanding scan. Both regressions now pass. The release process suites in `formal/local_process.py` and `formal/tls_process.py` cover cancellation, descriptor exhaustion, FIN, TLS and shutdown.

## Isolated measurements

Blood 0.0.28 release with local durability, shared i5-12400, NVMe/ext4 and loopback TCP. Use affinity 0,2,4,6 for the server and 8,10 for two libpq threads. Seed `items(k int PRIMARY KEY,v int)` with 128 rows, k = 0…127 and v = k + 100. Use 32 persistent main connections split by client index modulo two. Send one Simple Query `SELECT v FROM items WHERE k=<client index>` at a time in autocommit, resubmitting after validating one row and end-of-results. Reconcile the full table. Adding one to the expected values failed on the base. There was no writer in this isolated test.

Alternate order after one warmup pair. Warm each run for 300 ms and measure for 1.4 s. Count only requests starting and ending in the window, record monotonic latency and take per-run percentiles. Divide the reactor thread's schedstat runtime delta by verified queries. Sum remaining thread deltas separately. Read VmRSS after each run.

| Median over 17 pairs | Base f0082055 | First grouped sender 7c31045b |
| --- | ---: | ---: |
| Queries/s | 10,379 | 10,629 |
| p95 / p99 in µs | 8,647 / 15,998 | 8,912 / 21,141 |
| Reactor µs/query | 15.25 | 12.13 |
| Other server threads, ms/run | 139 | 179 |
| RSS in KiB | 20,548 | 22,148 |

Reactor time per query fell in 15 of 17 pairs (paired median −20.5%, MAD 8.5 percentage points, two-sided sign p=0.0023). Throughput improved in 8 of 17 (paired MAD 41.3 points). Median p99 and RSS rose. The sender shifts work off the reactor. These shared-host trials give no evidence of an overall throughput or latency gain.

In a separate 13-pair comparison against only keeping readable interest in place, the sender reduced reactor time in 10 pairs (12.09 to 10.38 µs/query, p=0.092). Median throughput was 22,901 vs 23,106 queries/s and p95/p99 was 4,076/9,082 vs 4,025/6,507 µs. In another seven pairs PostgreSQL 18.7 with fsync and synchronous_commit on reached 100,359 queries/s and 855/2,780 µs vs 43,439 queries/s and 2,205/4,449 µs for the grouped sender. Do not compare absolute rates across these windows.

Use separate `strace -ff -e sendto,epoll_ctl` runs to check thread ownership including startup and teardown. With eight clients all 2,579 sends ran on the reactor on the base. After the singleton and disconnect fixes the sender made 10,180 of 10,351 sends. The counts reflect different run lengths. No traced run contributes timing data.

## Progress under load

On the combined admission, generation, Prepared and socket build, populate a separate slow table with integer primary keys 0…32,767. Warm `SELECT sum(k) FROM slow`, then start the same query and repeatedly issue eight concurrent point reads against items (v = 3 × k). Verify each batch of eight and count it only if the scan socket is still unreadable after all eight results. Verify the sum and end-of-results each time. Over eight scans per protocol the base completed 904–1,736 Simple points and 288–544 Prepared points before the scan result. The combined build with eligibility cached at Bind completed 832–1,784 and 352–608 respectively. Repeating after the buffered-write integration on main gave 464–1,352 and 288–616. All scans completed. These counts test progress, not relative speed.
