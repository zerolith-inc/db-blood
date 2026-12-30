# Engine design assessment

**Edition 1** · [Assessed revision](https://github.com/zerolith-inc/db/tree/8630c791251fe55c51b9ee19c1e80f16a61e0921) · [Scope](https://github.com/zerolith-inc/db/issues/224)

Use this inventory to decide what to investigate, what evidence would change a decision and when to stop. Its questions cover eleven areas. They are a sample of risks, so a fraction of green rows would be misleading. Follow the [architecture map](architecture.md) for ownership, [AEL](../.ael/phase1.k) for obligations, [verification map](verification-map.md) for evidence limits and linked issues for delivery status. Historical results below apply only to the named fixtures.

## Run a bounded assessment

1. **Freeze the question.** Record the edition, IDs, revision, user operation, decision to make, budget and stop condition. For a general survey, take one pass over this edition, use existing records and mark missing evidence. Reserve experiments for selected IDs. For discovery outside the list, specify a time or case budget before starting.
2. **Test the claim.** Follow each operation through its [sibling paths](architecture.md#sibling-paths-to-check-together). Separate a recorded observation from a code inference and a proposed remedy. Record the smallest distinguishing input, expected result, source and missing evidence. Use the [performance review](#performance-review) when cost matters.
3. **Group by cause.** Match the affected operation, violated property and responsible decision. Attach a new SQL spelling or input distribution to that ID. Keep different causes separate even when both look slow. Link existing work before proposing another issue.
4. **Stop** when each selected ID has a disposition and a next decision condition, or the budget expires. List untouched IDs as Unassessed for this run. Return the decision, user impact, strongest evidence, uncertainty and smallest next check. Allow a result of “no change”. This exploration limit leaves required milestone reviews and release checks intact.

Escalate credible corruption, lost acknowledgments or isolation failures immediately through the appropriate [reporting channel](../SECURITY.md). Reproduce contract failures and keep a minimal regression. Schedule a performance fix against measured impact on a supported workload or a demonstrated work violation. For a large redesign, identify common causes across examples or a concrete blocked milestone, compare a smaller fix and state migration cost, tradeoffs and a rejection test. A technique in another database starts a question.

### Maintaining the inventory

- **Unassessed** means evidence is insufficient to classify the implementation. **Gap** means an absent capability or demonstrated violation in scope. **Partial** identifies narrower coverage. **Implemented** identifies an available mechanism needing outcome evidence. **Verified** requires a linked product result within the exact question's scope. **Excluded** needs a product reason. **Deferred** needs a trigger for reopening. These states convey no priority.
- During a design brief or after an escaped defect, revisit affected IDs. Update evidence in place, including the revision when it differs from the edition baseline. If a path, contract or fixture changes, reassess before carrying a result forward. Leave it pending if the evidence no longer applies. Keep detailed rationale and rejected alternatives on the linked issue.
- At milestone planning, review new questions from incidents, independent system designs, research and workload discovery. Start with the external failure mode before reading the implementation. Record candidates on the relevant issue with the evidence that would distinguish them. Revise the edition for a population change, explain additions and retirements and retain stable IDs. Compare runs over the same population. New topics wait for that review unless they need immediate escalation.

## Order of work

1. Protect correct results and durability throughout. Keep [M9](https://github.com/zerolith-inc/db/issues/217) first in Phase 2. CAT4 needs per-destination identity, rollback and receipts. CAT2 would matter for a rename rollout. It does not block adding a nullable column.
2. Establish evidence before widening performance work. Start at OPT2 and EX1, which distinguish small results from small work. Track mixed reads under [#197](https://github.com/zerolith-inc/db/issues/197), commit progress under [#178](https://github.com/zerolith-inc/db/issues/178) and unchanged bytes under [#198](https://github.com/zerolith-inc/db/issues/198). Separate scheduling delays, plan choice and write volume before assigning causes.
3. Use [#166](https://github.com/zerolith-inc/db/issues/166) for join and constraint work. Compare a local access-path fix against common plan selection if different query forms repeatedly lose ordering or early termination. Keep [M10 exact search](https://github.com/zerolith-inc/db/issues/219) independent of that decision. Revisit with [M11 index visibility](https://github.com/zerolith-inc/db/issues/220) and [M13 mixed writes](https://github.com/zerolith-inc/db/issues/222). Do not treat a new catalog, type registry or optimizer as a prerequisite without an observed dependency.

**Example decision.** Defer a general cost-based optimizer on OPT2 alone. A local fix could bound how much unrelated data the ordered fallback reads, while a shared planner could reuse estimates and ordering across joins and prepared statements. The latter adds planning time, statistics maintenance and invalidation. Reopen that choice if the same decision fails across those paths. Reject a redesign that cannot beat the smaller fix on held-out distributions while preserving point-read work and correctness.

## Performance review

The [performance specification](../.ael/performance.k) defines conditional targets. The [fork requirement](../.ael/storage.k) covers ordinary branches. The review records what is known. **All general bounds below remain pending.** A passing finite case, a correct answer and an elapsed-time comparison answer three different questions.

From the repository root in `nix develop`, use `tools/verify before evidence_integrity` to find the flow, then `ael inspect flow.performance_evidence` and `ael inspect requirement.portal_work` (substitute the target). Use the [performance procedure](../.agents/skills/db-performance/SKILL.md) for paired runs and [preflight](preflight.md) for controls. Preserve failed inputs, raw counters and the command. Report each result with its revision, scope, fixed variables, varied input, control outcome, observed limit and remaining gap.

| Requirement | Question | Available evidence and next distinguishing check |
| --- | --- | --- |
| indexed_read_work | IDX1 | [Executor counters](../pkg/executor/complexity_tests.blood) contrast ordered top four and forced scans, with separate tombstone cases. Add primary misses and trace all seeks across runs. |
| selective_page_work | OPT2 | Use the [boundary case](#repeat-investigation) below. Hold matches fixed as unrelated rows grow. |
| portal_work | EX1 | [Single-row drains](../pkg/executor/complexity_tests.blood) compare 16 and 64 rows. Separate first delivery and early close from total drain, including retained bytes. |
| top_k_work | EX2 | Count peak candidates and comparisons upstream of the limit. A full sort is the negative control. |
| projection_work | EX3 | Compare unloaded and wide text with the same count. Trace decoded payload separately from storage bytes. |
| notification_work | TX5 | Count pair comparisons over distinct sends and repetitions. Check delivery order and savepoint rollback. |
| unchanged_value_work | STO3 | [Paired WAL measurements](branch-kv.md#cost-of-updating-an-integer-beside-a-large-text-value) include a replacement control. Separate checkpoint and read amplification. |
| shared_storage | BR1 | [Scaling trials](../formal/perf_scaling.py) measure time. Count inherited rows copied and parent flushes directly. |
| branch_diff_work | BR4 | [Two-sided visits](../pkg/branches/complexity_tests.blood) compare 400 and 1,600 keys. Account for comparison setup, reversions and pagination. |

### Repeat investigation

A report of a slow five-row page with 33 matches belongs to **OPT2**. The [existing decision](../pkg/executor/fast_select.blood) probes up to one more than `max(32, stop * 4)` entries under its short-page conditions. [Exact capacity](../pkg/executor/wave8b_pushdown_plan_tests.blood) and [saturation with row policies](../pkg/executor/wave8a_lookup_plan_tests.blood) have tests. Neither establishes a work bound for matches concentrated at the far end.

Historical diagnostic on [6240b5b3](https://github.com/zerolith-inc/db/commit/6240b5b36f80e835b4aa514593572bfcc70185ee), Blood 0.0.28 release, local durable stores, shared i5-12400, one loopback client, Simple Query. Create `f(k bigint PRIMARY KEY, g bigint)` with keys 1 through 16000, g equal to 1 for 15968 through 15999 and 0 elsewhere. Create the index on g. Toggle g on key 16000 to vary the count. Compare with PostgreSQL 18.7 and check the returned keys on every run.

```sql
SELECT k FROM f WHERE g = 1 ORDER BY k LIMIT 5;
```

For 32 and 33 matches the first five keys stayed 15968 through 15972. Historical medians were 0.106 and 9.812 ms respectively (16 samples per condition). At 33 matches with LIMIT 9 the median was 0.113 ms. These observations motivate a work probe. They cannot establish asymptotic cost or current performance.

[The fuzz generator](../formal/perf_fuzz.py) distributes at most 192 initial rows over seven groups, at most 28 per group. Its ratio check also tolerates at least 50 ms under default settings. All 16 recorded slow samples passed that timing check. Stop this desk review here. Next measure entries visited at both ends of the table as N grows. If visits stay bounded, investigate other measured work before changing the planner. A repeat report with no new evidence adds no new project.

## Questions by area

### Indexes

[Ordered retrieval](https://www.postgresql.org/docs/18/indexes-ordering.html) and [partial index predicates](https://www.postgresql.org/docs/18/indexes-partial.html) motivate separate checks for order, eligibility and visibility under the [key contract](../.ael/key_order.k).

| ID | Question | State | Owner and evidence | Remaining risk or next check |
| --- | --- | --- | --- | --- |
| IDX1 | Can a point lookup or ordered page stop early? | Partial | [Point and range paths](../pkg/executor/fast_select.blood) have [work counters](../pkg/executor/complexity_tests.blood). | Vary missing keys, deleted versions and direction independently. |
| IDX2 | Can multi-column order survive a prefix restriction? | Partial | [Key encoding](key-order.md) supports per-column direction. [Scan selection](../pkg/executor/fast_select.blood) checks ordering separately. | Compare equality and multiple prefixes with mixed directions and NULLs. Check actual sort work. |
| IDX3 | Did forced scans yield the same observations in the 29 M5 comparison cases? | Verified | [Direct SQL](../pkg/executor/direct_tests.blood) and [M5 results](milestones.md) cover selected cases in M5. [Retained cuts](../.ael/readiness.k) have separate obligations. | Add partial predicates, private writes and compaction as separate cases. |

### Query optimization

Separate [statistics](https://www.postgresql.org/docs/18/planner-stats.html), [join enumeration and costing](https://www.vldb.org/pvldb/vol9/p204-leis.pdf) and [wrong-index diagnosis](https://docs.pingcap.com/tidb/v7.5/wrong-index-solution/). These motivate questions across the [SQL observation contract](../.ael/query_oracles.k).

| ID | Question | State | Owner and evidence | Remaining risk or next check |
| --- | --- | --- | --- | --- |
| OPT1 | Does single-column index choice reflect skew and correlated columns? | Gap | [read_path](../pkg/executor/planner.blood) chooses eligible definitions in order on this path. | Compare different index creation orders under fixed data before investing in statistics. |
| OPT2 | Does the choice account for how far a small page must scan? | Partial | [Posting fallback](../pkg/executor/fast_select.blood) uses a bounded probe from [#173](https://github.com/zerolith-inc/db/issues/173). See the [repeat investigation](#repeat-investigation). | Separate estimated selectivity from position in result order. |
| OPT3 | Can a filter restrict a join before intermediate rows multiply? | Partial | [Pushdown](../pkg/executor/query_pushdown.blood) has [inner join cases](../pkg/executor/wave8b_pushdown_plan_tests.blood). | Permute connected joins, measure intermediate rows and planning work, preserve outer join semantics. |
| OPT4 | Can a plan regression be attributed to a changed estimate or a fallback? | Unassessed | Compare [plan diagnostics](https://docs.cockroachlabs.com/docs/stable/troubleshoot-query-plan-regressions) with [available probes](../tools/perf-profile). | Trace one decision from estimates through observed visits. Revisit adaptive execution only with evidence of recurring mistakes. |

### Execution

[CMU's execution notes](https://15445.courses.cs.cmu.edu/fall2026/notes/14-queryexecution2.pdf), [DuckDB memory management](https://duckdb.org/2024/07/09/memory-management) and [startup versus total cost](https://www.postgresql.org/docs/18/sql-explain.html) motivate separate first-page, memory and concurrency checks.

| ID | Question | State | Owner and evidence | Remaining risk or next check |
| --- | --- | --- | --- | --- |
| EX1 | Does a small fetch avoid eager materialization and repeated copies? | Partial | [Prepared execution](../pkg/executor/prepared.blood) and [portal tests](../pkg/executor/portal_plan_tests.blood) cover position under the [portal contract](../.ael/portals.k). | Compare the first Execute, close and complete drain with a fixed snapshot. |
| EX2 | Can an ordered join limit bound extra memory? | Partial | [Join execution](../pkg/executor/joins.blood) can retain projected rows and sort keys. | Vary fan-out at fixed K. Separate upstream state from sort buffers and record spill or refusal under pressure. |
| EX3 | Can a count skip decoding an unused wide column? | Unassessed | [Aggregate handling](../pkg/executor/catalog_groups.blood) recognizes count-star. | Trace value decoding and bytes copied at the storage boundary, including a query consuming the column as control. |
| EX4 | Do prepared reads scale alongside writers? | Partial | [Worker dispatch](../pkg/executor/portal_worker.blood) has [wire observations](prepared-reads.md). [Mixed-load trials](read-scaling.md) record remaining scaling and tail-latency risks. | Hold writer progress fixed. Separate admission, per-row work and contention. |

### Catalog

Use PostgreSQL 18 [dependency tracking](https://www.postgresql.org/docs/18/ddl-depend.html) and [ALTER TABLE](https://www.postgresql.org/docs/18/sql-altertable.html) for user-visible behavior. [Online schema changes](https://www.cockroachlabs.com/docs/stable/online-schema-changes) motivate checking mixed schema versions during rollout.

| ID | Question | State | Owner and evidence | Remaining risk or next check |
| --- | --- | --- | --- | --- |
| CAT1 | Does renaming a table preserve its identity and dependent views? | Implemented | [Rename](../pkg/executor/relation_changes.blood) moves name keys while retaining object IDs. [View and foreign key test](../pkg/executor/prepare_view_tests.blood) exercises a rename and portable import. | Check chained views after rollback and restart against the [DDL contract](../.ael/postgres.k). |
| CAT2 | Can a rename avoid rewriting existing rows? | Gap | [move_relations](../pkg/executor/relation_changes.blood) removes old heap keys and writes rows under the new table name. | Measure WAL bytes and lock duration as rows and indexes grow. This is a cost concern, independent of SQL compatibility. |
| CAT3 | Do dependent objects block DROP unless cascading is requested? | Partial | [Schema changes](../pkg/executor/relation_changes.blood) handle dependencies. [DROP tests](../pkg/executor/drop_table_tests.blood) cover selected schemas, sequences and views. | Compare multi-level dependencies across schemas with PostgreSQL, including failed DDL in a savepoint. |
| CAT4 | Can an operator stage a nullable column addition across a frozen set of production branches? | Gap | [Transactional DDL](../.ael/postgres.k) covers one branch. The [CLI](../pkg/cli/command.blood) lacks the [M9 rollout](https://github.com/zerolith-inc/db/issues/217) operation. | Check canary promotion, isolation of a failed destination and receipt recovery after a lost reply. This scope excludes renames. |

### SQL semantics

Compare PostgreSQL 18 [type conversion](https://www.postgresql.org/docs/18/typeconv.html), [constraints](https://www.postgresql.org/docs/18/ddl-constraints.html) and [row policies](https://www.postgresql.org/docs/18/ddl-rowsecurity.html) with the [expression contract](../.ael/expressions.k).

| ID | Question | State | Owner and evidence | Remaining risk or next check |
| --- | --- | --- | --- | --- |
| SQL1 | Do scalar casts and assignments preserve type modifiers and error positions? | Partial | [Text conversion](../pkg/executor/text_casts.blood) and [input tests](../pkg/executor/input_validation_tests.blood) cover selected values. [Resolution cases](../formal/postgres/resolution.py) establish reference behavior. | Replay boundary inputs through both direct SQL and bound parameters. Compare type IDs, modifiers and diagnostics against [PostgreSQL targets](https://github.com/zerolith-inc/db/issues/145). |
| SQL2 | Do array and element type IDs agree in storage and binary exchange? | Implemented | [Codec](../pkg/catalog/codec.blood) maps both directions. [Wire conversion](../pkg/executor/wire_types.blood) encodes arrays. | For each supported pair, round-trip a typed array through a prepared statement, including NULL elements and non-default bounds. |
| SQL3 | Does an unknown predicate pass CHECK but fail to grant row access? | Implemented | [CHECK](../pkg/executor/constraints.blood) rejects false. [Policy evaluation](../pkg/executor/policy.blood) requires true. [Predicate laws](../formal/Predicates.lean) concern truth values. | Run the same nullable expression under both rules through plain and prepared writes. Compare SQLSTATE and visible rows. |

### Transactions

PostgreSQL 18 [isolation](https://www.postgresql.org/docs/18/transaction-iso.html) and [savepoints](https://www.postgresql.org/docs/18/sql-savepoint.html) define observable boundaries for the [isolation contract](../.ael/isolation.k).

| ID | Question | State | Owner and evidence | Remaining risk or next check |
| --- | --- | --- | --- | --- |
| TX1 | Can a READ COMMITTED key-value read keep its two-key snapshot during publication and collection, then refresh? | Verified | [Engine](../pkg/transactions/engine.blood), [native case](../pkg/transactions/transactions_tests.blood) and [M4 results](milestones.md) cover this [schedule](transaction-schedules.md#coverage-in-bloods-key-value-layer). | Assess split SQL fetches and authorization separately. |
| TX2 | Do nested savepoints restore the right writes, locks and failed statement state? | Partial | [Savepoint handling](../pkg/transactions/savepoint.blood) and [M4 results](milestones.md) cover key-value rollback and lock waits. [SQL scenarios](../formal/savepoint_process.py) exercise additional state. | Compare repeated names, RELEASE followed by outer rollback, temporary objects and open portals on live connections. |
| TX3 | Do cancellation and deadlock resolution release the right waiter without publishing aborted writes? | Partial | [Contention contract](../.ael/contention.k) specifies queue handoff. [Conflict tests](../pkg/transactions/conflict_tests.blood) cover cycles and cancellation. | Replay the three-writer cycle over SQL and check the victim's error, survivors and final rows. |
| TX4 | Are serializable conflicts detected across range reads and later writes? | Partial | [Conflict tracking](../pkg/transactions/ssi.blood) has [cases](../pkg/transactions/ssi_tests.blood) for empty range scans and overwrites. | Compare committed histories and retry outcomes under overlapping predicates, including rollback. Individual schedules cannot establish general serializability. |
| TX5 | Does notification deduplication scale with the number of sends? | Gap | [Staging](../pkg/transactions/notify.blood) scans preceding actions for each distinct pair. | Contrast distinct and repeated pairs in one transaction. Check queue accounting separately. |

### Operations

Use PostgreSQL 18 [monitoring](https://www.postgresql.org/docs/18/monitoring-stats.html) and [resource consumption](https://www.postgresql.org/docs/18/runtime-config-resource.html) to ask what operators can observe and control. [Branch scope](../.ael/branch_scope.k) and [foreground priority](../.ael/control.k) supply product-specific requirements.

| ID | Question | State | Owner and evidence | Remaining risk or next check |
| --- | --- | --- | --- | --- |
| OPS1 | Are local SQL credentials for A/staging denied access to main and B/staging? | Verified | [Startup admission](../server.blood) denied both in the [M6 run](milestones.md) of the [workspace scenarios](../formal/local_workspace.py). | This result covers the specified local identities. Recheck stale sessions during failover separately. |
| OPS2 | Do protected branches share admission while work uses spare capacity and cancellation remains available? | Partial | [Server scheduling](../server.blood) and [process scenarios](../formal/protected_admission.py) complement a [single-slot model](../formal/ProtectedAdmission.tla). | Vary connections per branch under sustained contention. Check grants by branch identity and cancellation progress separately from latency. |
| OPS3 | Can operators tell which resource limits writes during an archive outage? | Implemented | [Host status](../pkg/host/status.blood) exposes degradation and limiting resources. [Single-writer probes](../formal/single_server.py) inspect CLI output. | Check transitions before, during and after an upload outage against [host requirements](../.ael/host.k), including stale coverage after restart. |

### Storage

Use the [RocksDB tuning guide](https://github.com/meta/rocksdb/wiki/RocksDB-Tuning-Guide#amplification-factors) to separate read, write and space costs. [Storage invariants](../.ael/storage.k) require the same visible rows across layouts and cache eviction.

| ID | Question | State | Owner and evidence | Remaining risk or next check |
| --- | --- | --- | --- | --- |
| STO1 | Can cold reads fetch only overlapping blocks and detect damaged data? | Implemented | [Run index and cache](../pkg/storage/run.blood) and [cold reads](../pkg/branches/database.blood) have [byte-range tests](../pkg/branches/run_tests.blood). | Count actual reads through SQL with cold and warm caches, overlapping runs and tombstones. |
| STO2 | Does the cache bound total memory as retained history grows? | Partial | [Block caching](../pkg/storage/run.blood) coexists with [resident history in local branch KV](branch-kv.md). | Hold the working set fixed. Measure peak memory at startup, steady state and checkpoint as history grows. |
| STO3 | Did integer increments avoid logging the entire unchanged 64 KiB text on the measured build? | Verified | [Value sharing](../pkg/branches/shared_value.blood) and [paired results](branch-kv.md#cost-of-updating-an-integer-beside-a-large-text-value) for [#205](https://github.com/zerolith-inc/db/issues/205) show 190 median WAL bytes per increment on `34d96080`, versus 65,731 for replacement. | This excludes checkpoints and says nothing about latency. Vary update positions and retained cuts. |
| STO4 | How much disk space must remain free during compaction? | Partial | [Retention accounting](../pkg/branches/retention.blood) separates installed bytes and estimates. [Generation switches](../pkg/commit/cutover_space_tests.blood) have space tests. | Record peak simultaneous bytes across old and new generations while an archive pin delays collection. |

### Recovery

[PostgreSQL WAL](https://www.postgresql.org/docs/18/wal-intro.html) motivates the ordering questions. The [commit contract](../.ael/commit.k) sets the durability boundary for each profile.

| ID | Question | State | Owner and evidence | Remaining risk or next check |
| --- | --- | --- | --- | --- |
| REC1 | Does local KV recover complete batches and reject a missing required prefix in the M2 fixtures? | Verified | [Recovery](../pkg/commit/recovery.blood) underwent [14 forced stops, 185 short tails and 555 missing-data cases](local-kv.md#verification-scope). | Assumes synced data survives. Process kills do not simulate device power loss. |
| REC2 | Can a grouped commit detect a missing acknowledged suffix after rotation? | Implemented | [Group writes](../pkg/commit/store.blood) preserve [independent head evidence](recovery-order.md#why-the-local-group-still-has-three-barriers). [Fault tests](../pkg/commit/group_recovery_tests.blood) interrupt sync and replay. | Keep the three barriers unless a replacement detects the same loss. Rolling back both head and WAL exceeds this guarantee. |
| REC3 | Did the three-disk loss exercise restore exactly the reported archive position? | Verified | [Restore](../pkg/commit/restore.blood) and [archive dependencies](../.ael/archive_gc.k) apply. [M7](milestones.md) records position 6 on an isolated writer in the [HA exercise](../formal/ha_server.py). | Distinguish the published archive position from newer local acknowledgments. Recheck with interrupted uploads and collection. |

### Replication

Use [Raft's election and log safety questions](https://raft.github.io/raft.pdf) to examine [Zerolith's three-member agreement protocol](../.ael/quorum.k). The [finite model](quorum.md) covers one leadership change.

| ID | Question | State | Owner and evidence | Remaining risk or next check |
| --- | --- | --- | --- | --- |
| REP1 | Did the isolated leader refuse fresh reads and new writes in M7? | Verified | [Quorum checks](../pkg/replication/quorum.blood) fenced both in the [recorded three-profile run](milestones.md). | Distinguish authorization from delivery of an earlier response. Check pinned reads separately. |
| REP2 | Does an accepted prefix survive a failed publication and later elections? | Implemented | [Adoption](../pkg/replication/quorum.blood) has [handoff tests](../pkg/replication/handoff_tests.blood) and [restart cases](../pkg/replication/accepted_prefix_tests.blood) for [#122](https://github.com/zerolith-inc/db/issues/122). | Exercise successive process promotions with a longer minority tail and compare ordered transaction identities. |
| REP3 | Can a lagging member catch up within bounded time and memory? | Partial | [Suffix transfer](../pkg/replication/transfer.blood) supported [M7 catch-up with 4 MiB of new row data](milestones.md). | Vary lag and concurrent writes. Record bytes resent, peak memory and time to rejoin after disconnects. |

### Branching

[Neon's branch model](https://neon.com/docs/introduction/branching) motivates separate questions about sharing and isolation. Zerolith adds [historical cuts and two-sided comparisons](../.ael/branches.k).

| ID | Question | State | Owner and evidence | Remaining risk or next check |
| --- | --- | --- | --- | --- |
| BR1 | Does a fork share inherited data without copying parent rows? | Implemented | [Catalog creation](../pkg/branches/catalog.blood) records a source cut under the [sharing requirement](../.ael/storage.k). [Scaling probes](../formal/perf_scaling.py) exercise fork creation. | Vary parent rows separately from ancestry depth and count copied bytes and forced flushes. |
| BR2 | Did the child and restored snapshot retain the expected rows after parent edits, deletion and restart in M3? | Verified | [Branch KV](../pkg/branches/database.blood) matched [14 full-copy steps](milestones.md#m3-walkthrough) under the [oracle contract](../.ael/branch_oracle.k). | The walkthrough uses two keys. Include concurrent SQL and schema edits in separate assessments. |
| BR3 | Do open readers and pending reviews keep their required history through collection? | Implemented | [Compaction](../pkg/branches/compact.blood) tracks readers, pins and review cuts. [Stateful cases](branch-kv.md#additional-checks-for-history-reclamation) cover one active reader. | Overlap review expiry, snapshot release and multiple open readers across the 24-hour boundary. |
| BR4 | Does comparison work follow changed keys when both sides inherit a large base? | Partial | [Comparison](../pkg/branches/comparison.blood) has [visit and allocation checks](../pkg/branches/complexity_tests.blood) with 400 and 1,600 inherited keys. | Hold the delta fixed while varying depth, reverted edits and page count. Include cumulative work across all pages. |
