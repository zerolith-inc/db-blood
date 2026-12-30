# Next engine design

**Rust is selected for the next engine.** [Decision and scope](https://github.com/zerolith-inc/db/issues/228) · [AEL decisions](../.ael/host.k) · [Current Blood architecture](architecture.md)

The current release, default build and Phase 1 acceptance runs still use Blood. This document describes the target and the experiments needed before switching. No candidate results are implied. Keep a single self-hosted executable and a local profile with no managed service.

The first design question is whether ordinary PostgreSQL applications can run fast without giving up isolated branches. The [read experiment](read-scaling.md) found serialized admission and protocol work even with multiple execution threads. The [small-page investigation](design-assessment.md#repeat-investigation) found an access choice sensitive to where matches fall. Translating the packages line by line would carry both problems forward.

## What carries over

Start with a fresh Rust specification. Keep the public SQL, wire, CLI and management contracts, supported deployment profiles, observable guarantees and performance limits. The [Phase 1 graph](../.ael/phase1.k) and its pins continue to govern the Blood release. A single AEL entry can mix a guarantee with an implementation choice, even when labeled a requirement or interface.

| Product acceptance | Open design choice |
| --- | --- |
| An ordinary [fork](../.ael/branches.k) captures one committed cut, isolates later writes and requires no inherited row copies, parent scan or forced parent flush at fixed metadata and lineage. | Sharing files and a WAL tail as described in [shared_storage](../.ael/storage.k), sharing tree roots or another representation. |
| Acknowledged changes survive the configured failures in database order. A fork racing an update sees a complete before or after state. | How to establish that order, how many workers coordinate it and how durable state is encoded. |
| A suspended portal preserves its view, checks authority on resume and meets both [first-page and drain bounds](../.ael/performance.k). | Planner structure, operator interfaces, cursor representation and task scheduling. |
| An operator can identify and restore the advertised cut. An incompatible store is refused without mutation. | File headers, checkpoint layout, upload protocol and collection algorithm. No in-place format compatibility is promised. |

The following architecture is a candidate for experiments. A different design can qualify by meeting the same obligations. There is no requirement to reproduce the Blood package graph, on-disk structures or internal call sequence.

## Candidate execution and ownership

Partition **connection handling by session**, **parallel work by bounded tasks** and **commit order by database**. A busy branch may use multiple workers. An idle branch costs metadata, with no dedicated thread, connection pool or private copy of the cache.

```mermaid
flowchart TD
    sql["Session owner"] -->|"SQL and parameters"| bind["Bind names and types"]
    bind -->|"Typed expressions and dependencies"| plan["Choose a physical plan"]
    plan -->|"Read or write operators"| exec["Execute under a pinned view"]
    view["Versioned catalog and storage"] -->|"Visible rows and indexes"| exec
    exec -->|"Bounded result batches"| sql
    exec -->|"Private transaction changes"| order["Validate in database order"]
    admin["Management dispatch"] -->|"Authorized intent and request identity"| order
    order -->|"Ordered group"| log["Durable log and HA agreement"]
    log -->|"Durable prefix"| publish["Publish one coherent version per commit"]
    publish -->|"New roots"| view
    publish -->|"Commit outcome"| sql
    publish -->|"Management receipt"| admin
```

Edges show ownership and data movement. A worker can call several stages inline. A row returned by a statement inside a transaction carries no promise that the transaction has committed.

| Owner | Owns | Boundary |
| --- | --- | --- |
| Session | Socket, protocol order, transaction handle, prepared statements, portal position, cancellation | Decode once. Preserve Simple and Extended error timing, formats, Flush and Sync. Workers never race to write a socket. |
| Management dispatch | CLI and API authorization, request identity, retry lookup and rollout state | Check current authority before consulting a receipt. Match the canonical payload under the [request key](../.ael/control.k). Return a recorded outcome or reject a mismatch. Submit new work to Commit, which repeats the check in order to settle concurrent retries. |
| Admission | Global capacity, fair scheduling by protected branch, work-branch surplus | Reserve progress for recovery and cancellation. Charge queue slots, outstanding bytes and CPU across all session owners. |
| Workers | Execution of admitted tasks, local scratch and cancellation checks | Return results and release reservations on completion or cancellation. Never select a new view or publish edits independently. |
| Catalog and binder | Object identity, schema revision, dependency edges, type and operator semantics | Produce typed slots, coercions, comparison and hashing rules, volatility, privileges and result metadata. Names resolve within the effective namespace. |
| Planner | Equivalent rewrites, eligible access paths, required order, row demand and work estimates | Every path states its ordering, columns, residual checks, blocking behavior and memory needs. |
| Executor | Operator state, bounded batches and backpressure | Consume demand from a client or parent operator. Produce rows or stage edits without publishing them. |
| Transactions | View acquisition, private changes, predicates, locks, savepoints and logical charges | All access paths use the same visibility and conflict rules, including empty reads. |
| Storage | Sorted runs, point and range cursors, block cache, checkpoint and reclamation | Return versions in key order under a pin. Expose observed work, never decide user authorization. |
| Commit | Per-database order, durability, receipts, publication and recovery | Publish only complete durable decisions. Record terminal management rejections as well as successful outcomes. |
| Background scheduler | Bounded scheduling and retries for checkpoint, compaction, archive and collection jobs | Charge each job to Admission. Storage controls local generations and deletion. The archive publisher controls the external restore point. |
| Archive publisher | Pinned uploads, dependency verification and conditional publication | Resolve a lost publication reply against the selected manifest before retrying. Advertise only an independently restorable position. |

### Read example

Consider a child branch with a private update and a bound query requesting the first five matching keys in order.

1. Resolve the branch by immutable identity. Check database, scope, credentials and target at admission and dispatch. Acquire the view when the statement first needs it, including during binding where required. Never defer that decision to the worker that happens to execute a batch.
2. Bind to a versioned catalog. Use one typed representation for Simple, Prepared and general execution. A one-key read can immediately select an eligible seek after binding. It skips expensive plan search and still uses the same coercion, policy, visibility and error rules. Cache plans against schema and object identities, effective namespace, relevant session settings, role and policy dependencies. Revalidate on use, including after rollback or temporary shadowing. Never cache authorization as a plan property.
3. For `SELECT k FROM f WHERE g = $1 ORDER BY k LIMIT 5`, compare an ordered range on `(g,k)`, a posting list plus bounded selection, and an ordered primary scan with filtering. Estimate startup and total work separately. Frequency alone cannot predict how far an ordered scan must travel. With uncertain estimates, cap speculative reads and retain a complete alternative. Charge both attempts. Switch before emitting rows. Never repeat visible effects. A result prefix is final only after proving its order and visibility.
4. Carry the [contracted snapshot](../.ael/isolation.k) through execution. A view names database, scope, immutable target, ancestor cuts, snapshot, visible prefix of private edits, catalog and storage generations and a reclamation pin. Preserve the [live DDL exceptions](../.ael/transactions.k). In particular, BEGIN alone does not freeze a repeatable-read view.
5. Merge private, branch and inherited versions under the cut. A winning deletion hides older values. Check candidate references against visible rows, policies and residual predicates before counting matches. Fetch only required columns where the format permits. A matching ordered cursor stops at five eligible rows. A blocking sort must first establish the winners.
6. Retain cursor position and pins across suspension. Check authority again at **every** Execute, including an empty terminal fetch. Only an executing fetch may finish after retirement. Exact-size batches suspend as required by the [portal contract](../.ael/portals.k). On close, error or cancellation, release cursor buffers and pins according to transaction ownership. Closing a RETURNING portal cannot undo the statement.

Cap plan search independently of execution. Start with exact point, range and bounded-order choices. Expand statistics and join enumeration only when measured errors on held-out shapes justify their collection, invalidation and planning overhead. Keep ordering, NULL behavior, outer joins, diagnostics, locking and volatile expressions as rewrite constraints.

### Writes, forks and recovery

- **Prepare in parallel.** Build private changes keyed by logical table and row identity. Maintain row, secondary index and catalog edits together. Use one mutation path for SQL and approved changes, with separate admission rules for each. Lock on database, branch and logical object identity. Sharing a file must never serialize unrelated branches. Track predicate misses for serializable conflicts. After a lock wait, apply PostgreSQL's isolation-specific recheck or abort rules.
- **Account once.** Reserve a principal's logical row and byte budgets across sessions before staging effects. Track physical memory and I/O separately. Restore savepoint-local state on rollback, preserving independently published effects such as existing sequence advances. Physical sharing cannot discount the [logical meter](../.ael/logical_meter.k).
- **Decide in order.** One authority per database orders commits, branch operations and management results. Validate against earlier decisions in that order, including pending predecessors in a group. Recheck write authority, read/write conflicts, constraints and budgets. Reprepare or reject stale work under the existing isolation contract. A live fork captures the version immediately preceding its publication, even when the parent changed after the request arrived.
- **Persist and publish.** Batch independent encoding and overlap preparation with sync. Keep log linkage and publication ordered. Local and single_s3 require local durable commit evidence. In ha_s3 also require a fenced majority, including current authority for fresh reads. Expose the new catalog, rows, indexes, accounting and successful management receipt atomically at the decision's version. Acknowledge only after durable publication. No speculative successor may leak to readers.
- **Resolve failure.** Discard unsubmitted edits on abort. Fence uncertain submissions and dependent successors until recovery determines the authoritative prefix. Never treat a dropped reply as proof of rollback. After reauthorization, identical management retries recover the stored outcome for the original identity. A new SQL submission is distinct. Verify the [recovery boundary](recovery-order.md) and [leader handoff](quorum.md) independently.

This candidate keeps unrelated work outside its ordered section. Compare a single sequencer with parallel validation and ordered publication. Reject either if it violates the [commit guarantees](../.ael/commit.k) or fails the agreed writer progress and latency limits. Measure validation time, queue delay, group size and sync cost separately.

### Storage and resource limits

Use stable internal object IDs for new storage keys. Resolve SQL names and PostgreSQL-visible identifiers through catalog versions. Rename changes mappings and dependencies. It must preserve identity and all historical names without rewriting the heap. Keep physical generations separate from logical IDs so a table rewrite can replace its layout without overwriting retained data.

Start with shared immutable indexed runs and branch-local deltas. Read overlapping blocks on demand, bound cache residency by bytes, and keep pinned data recoverable even after cache eviction. Compare point seeks and streaming merges with the eager branch model. Measure startup memory, cold reads, reclaimed bytes, write amplification and temporary space under concurrent checkpoints. An ordinary fork shares the committed tail and run roots. A masked fork must prevent access to unmasked ancestors. A diff pins both cuts and the common base, traverses changed ranges and drops reverted edits.

Compare against a copy-on-write tree on the same update and retention trace. Reject a layout that loses a retained view, copies inherited rows on an ordinary fork, or exceeds the agreed write amplification or peak space budget during checkpoint and catch-up. Count both generations, temporary output and retained log bytes. A faster seek cannot offset a failed bound.

Storage coordinates [collection](../.ael/archive_gc.k) with the archive publisher. Register the upload pin before copying and protect the previous restore point until its replacement is verified and published. Serialize the final deletion check with pin admission and root changes. Include late pins, retained branches, published roots, in-flight uploads and their transitive dependencies. Stop collection if reachability is uncertain. Retain uncovered log records during an outage.

Every task needs a bounded queue and memory reservation. Stop producing batches on a full output buffer. Reserve resources for lock wakeups, cancellation and recovery independently. Blocking operators may spill only to accounted temporary storage with cancellation cleanup. If exact execution cannot complete within limits, surface the applicable error. Never truncate silently. Budget compaction and archive I/O separately and apply backpressure before losing space needed for safe publication.

## Phase 2 boundaries

| Work | Design consequence |
| --- | --- |
| [M9 rollout](https://github.com/zerolith-inc/db/issues/217) and [SDK](https://github.com/zerolith-inc/db/issues/218) | Keep rollout first. Freeze destination IDs and migration definition. Require explicit canary start and stage promotion. Recheck authority and schema per destination and commit DDL, checks and receipt together. On failure roll back that destination's uncommitted work, pause new admissions and reconcile in-flight receipts, including lost replies. Resume only unfinished work. Repair committed changes by forward migration. Keep typed clients on public SQL and management protocols. |
| [M10 exact retrieval](https://github.com/zerolith-inc/db/issues/219) | Bind graph, text and vector operators to the same scoped row identities and view. Establish exact execution before indexed alternatives. Exclude unauthorized candidates before computing statistics, ranks or limits. |
| [M11 indexes](https://github.com/zerolith-inc/db/issues/220) | Track coverage by generation and cut. Incorporate private writes, branch overlays and tombstones. Fall back to the exact authorized scan when coverage is incomplete. Recheck results after rebuild and recovery. |
| [M12 review and MCP](https://github.com/zerolith-inc/db/issues/221) | Pin cited versions and the reviewed change set. Revalidate approvals and conflicts at application. Use the same scoped management operations from all clients. |
| [M13 mixed load](https://github.com/zerolith-inc/db/issues/222) | Keep exact results as the reference. Freeze approximate recall criteria, filter populations and writer progress before comparing latency. Keep model choice, chunking and embedding generation outside the engine. |

## Rust implementation choices

Keep session state local. Pass immutable plans and pinned roots across workers with explicit lifetimes. Borrow batch data within a task and transfer ownership only when a result must outlive it. Prefer local execution for cheap point operations. Compare against mandatory cross-thread dispatch using the same requests. A worker count alone cannot show useful parallelism.

The following are candidates for isolated experiments. None is a new dependency of this change.

| Boundary | First option to evaluate | Reject or narrow if |
| --- | --- | --- |
| Parse and wire | Retain PostgreSQL parsing through [pg_query](https://docs.rs/pg_query/) and evaluate [pgwire](https://docs.rs/pgwire/) codecs separately | The pinned dialect, diagnostics, binary formats or suspension behavior drift, or a point request must rebuild a large syntax tree. |
| Scheduling and transport | Compare a bounded async socket driver with session-local execution and a fixed CPU pool against the simpler single-owner path | Queueing or copying dominates, cancellation stalls, or independent connections lose progress. |
| Analytics | Evaluate [Arrow and DataFusion operators](https://datafusion.apache.org/library-user-guide/query-optimizer.html) behind typed batch boundaries | Conversion outweighs the work, SQL semantics change or the framework must own visibility. Keep the short point path independent. |
| Object I/O and search | Evaluate [object_store](https://docs.rs/object_store/) for transfer and [Tantivy](https://github.com/quickwit-oss/tantivy) for lexical candidates | Retry, cancellation, exact ranking or snapshot behavior cannot be isolated from product rules. |

Keep visibility, conflict decisions, commit order, archive publication, resource policy and PostgreSQL observations under product control. No crate choice changes the replication protocol. Keep the Rust product workspace separate from verification fixtures. Introduce build wiring with the first verified slice. Until then the [development commands](development.md) stay unchanged.

## Acceptance by product guarantee

Keep the Blood release runnable as the default while validating the Rust candidate separately. Keep [Rust comparison fixtures](../verification/rust/) independent of both products. A disagreement between engines is a lead. Resolve it against PostgreSQL 18.7, the relevant AEL contract or an independent model.

1. **Specify each obligation first.** Write the successor AEL requirement, permitted observations, work limits and a failing control before implementing a slice. Use `tools/verify before`, the [operation schedules](../formal/vectors/operations.tsv) and [preflight cases](../formal/vectors/preflight.tsv) to find overlooked outcomes and regressions. Keep public cases and their populations fixed. Leave checks specific to an obsolete mechanism with Blood. If a check also protects a product guarantee, require independent coverage of that guarantee in Rust. Reuse a model only where its assumptions hold.
2. **Choose independent observations.** Replay [wire exchanges](../formal/extended_process.py) using fresh stores. Preserve expected frames, SQLSTATEs, transaction status and observer reads. The [SQL recovery probe](../formal/sql_process.py) reads a ZHD2 header. Leave that decoder in the Blood suite. For Rust, demonstrate that an independent check detects duplicate publication even when row contents agree. A new storage design needs its own internal fault tests.
3. **Check the checks.** Exercise real candidate logic under a seeded clock, scheduler and faultable I/O following the [simulation contract](../.ael/simulation.k). Record the event trace, replay twice and reject unused events or unreached injections. Compare retained views with independent eager copies. After a valid run, deliberately resurrect a deleted key and require the first divergent read to fail. Repeat crash, restart and partition cases with real processes and files.
4. **Gate the switch.** Require evidence per product obligation across local, single_s3 and ha_s3, clients and management paths. Record revision, toolchain, server and probe digests, commands, inputs and raw observations per candidate. Block on uncovered guarantees, skipped public cases, weakened floors or controls that no longer detect their fault. Revalidate [work bounds](../.ael/performance.k) with candidate counters. Keep unmeasured performance pending and preserve existing regression gates. Review AEL ownership, verifier bindings and pins with the matching build, CI and release changes before switching defaults.

## First implementation slices

1. **Local durable history.** Specify the format boundary and independent recovery inspector before writing candidate storage. Use fixed-width keys and two rows. Publish, fork, overwrite, delete, compact and restart. Preserve the child across parent changes. Interrupt both sides of sync and publication. Detect missing acknowledged history and duplicate replay. Exercise the same transition rules with deterministic scheduling and real files.
2. **One SQL path end to end.** Drive a local release binary over loopback through Parse, Bind, Execute and Sync as well as Simple Query. Add typed point and ordered reads, an indexed update, a scoped fork and recovery before broadening SQL. Run the combined witness below. Instrument setup through first delivery and complete drain separately.
3. **Widen coverage by contract.** Add catalog changes, joins, concurrency, agent workflows and branch operations against their pinned schedules. Validate single_s3 archive and restore, then three-member agreement, process failure and recovery. Run Phase 2 checks as each feature lands. Never inherit a Blood result for a missing candidate path.
4. **Switch once.** Keep stores separate. Reject incompatible formats before mutation. Rehearse an explicit transfer into a fresh store with verified retained identities, cuts, scopes, receipts and SQL results before promising continuity. A logical export of live rows alone cannot preserve history. Retain the old store for abort before accepting writes on the new one. After new writes, require verified recovery or reconciliation before moving traffic back. Switch default builds, evidence and distribution together only after review.

### Combined witness

Use independent reader credentials and management authority. Start with rows (1,10) and (2,20) on main. Bind an ordered portal on each of two explicit reader transactions and fetch one row before a writer changes both values to 11 and 21 in one transaction. Use barriers around the writer and a live fork to exercise each [publication order](../.ael/fork_order.k).

| Interrupt or change | Required observation | Fault the check must distinguish |
| --- | --- | --- |
| Revoke one reader before the second fetch | Deny that resume. After commit the other reader still sees 20 for key 2. A fresh authorized statement sees 21. | Reuse Bind authorization or replace the pinned view. |
| Publish the fork before or after the parent | The child has (10,20) or (11,21) respectively, even if the fork was requested first. | Capture at request time or publish a mixed pair. |
| Lose the successful fork response and restart | Observe the original child A independently. Retry with the same authorized request. Require A and a single creation for that request. | Repeat the effect. |
| Retire A and reuse its name for B under a new request ID | Retry the original request with current authority. Require A's original ID and source cut. B remains live and unchanged. | Resolve the retry by name or revive A. |

Finish the portal observations before the restart. Preserve [retry and retirement cases](authority-retry.md) as separate controls. This combined test remains pending.

### How to reject a slower design

Use PostgreSQL 18.7 as the common baseline. The maintainer's design goals for the Rust transition are 3× aggregate OLTP throughput and 5× throughput for primary-key reads. These are planning goals, independent of CI floors and benchmark approval. A large gain in one workload cannot excuse losses in another. Obtain separate agreement on any benchmark change before **any affected run or claim**, including exploratory runs. Specify the workload set, weighting, metrics, per-case limits, noise treatment and disqualifying errors.

Keep the [recorded read workloads](read-scaling.md), [write workloads](local-frame-preparation.md) and [small-page case](design-assessment.md#repeat-investigation) separate from the combined witness. Compare the existing implementation, a narrower fix where feasible, the candidate and pinned PostgreSQL on supported common inputs. Freeze populations and thresholds before running. Match cores, storage, protocol, durability, isolation, offered load and successful writer progress. Report failures, retries, queue delay, first page, drain, peak bytes, inspected entries, copies, syncs and latency distributions. Preserve per-workload misses alongside any aggregate.

Reject a scheduling change that gains read throughput by starving writes. Reject an eager portal even if its drain is fast. Reject a plan that reads an unrelated prefix proportional to the whole table at fixed match count. Treat unmeasured paths and noisy timing as pending. The [assessment](design-assessment.md) and [performance evidence flow](../.ael/performance.k) govern follow-up. A language switch confers no benchmark result.
