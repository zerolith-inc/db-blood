---
name: db-design
description: Use before designing, implementing, optimizing or reviewing the Zerolith DB engine written in Blood to bound cumulative complexity, avoid Blood hot-path copy traps and keep rule ownership single-sourced.
---

# Design for single ownership and bounded cost

Read [`.agents/skills/blood/SKILL.md`](../blood/SKILL.md) for Blood language rules and [`docs/architecture.md`](../../../docs/architecture.md) for package boundaries. For behavior, contract or verifier changes, pair this guide with [`db-verification`](../db-verification/SKILL.md).

## 1. Trace the full execution path and single owner

1. Run `nix develop -c ael contract <path>` to inspect component ownership and invariant obligations. Use `nix develop -c blood map --sig 'pkg/<pkg>/*'` and `blood show --callers <symbol>` to find existing helpers before writing new ones.
2. Check every sibling execution path that shares the same PostgreSQL 18 rule:
   - **Wire & portals**: Simple Query vs Extended Query (`Parse` / `Bind` / `Describe` / `Execute` / `Flush` / `Sync` in `pkg/pgwire` and `pkg/executor/prepared.blood`).
   - **Query execution**: `pkg/executor/fast_select.blood` fast paths vs general `relational.blood`, `locking_read.blood`, `write.blood` and `catalog_query.blood`.
   - **Relation scope**: durable branch tables (`pkg/branches`, `pkg/catalog`) vs session-local temporary shadows (`pkg/transactions/temporary.blood`) and row-level policies (`pkg/executor/policy.blood`).
3. **Deduplicate product rules, never oracles**:
   - Inside product packages (`pkg/*` and root server binaries), one module must own each rule (key encoding, type coercion, NULL truth table, SQLSTATE mapping, lock compatibility, GUC resolution, permission checks). Two product owners of the same rule drift under bug fixes.
   - Keep reference models and verifiers (`formal/*`, `verification/rust/*`, `pkg/branches/model.blood` eager full-copy oracle, and independent test expectations) intentionally separate from engine execution paths. Sharing implementation code with its oracle hides defects.

## 2. Bound cumulative complexity, memory and I/O

Before coding, identify the scaling variables ($N$ scanned/input rows, $K$ output/limit rows, $B$ portal fetch batches, $C$ columns/parameters, $T$ active sessions, $D$ branch ancestry depth, $H$ retained versions) and calculate **cumulative** cost across the full operation lifecycle:

- **Resumed & batched protocols**: `Bind` followed by $B$ `Execute(limit)` calls must not re-parse, re-decode catalog schemas or rescan/re-copy all remaining rows per batch ($O(B \cdot N)$). Stage or stream cursor progress so total work across all batches is $O(N)$ (or $O(K)$ when index-ordered without blocking operators).
- **Point & bounded lookups**: Prefer ordered composite prefix/range seeks (`pkg/keys`, `pkg/storage`) over full-table or full-branch scans. Keep `LIMIT K` streaming when sort order matches the access path.
- **Event loop & group commit**: In `server.blood`, `pkg/commit` and `pkg/transactions`, avoid $O(T^2)$ full-session rescans per client readiness event. Measure kernel sync count (`fdatasync` / `fsync`) and metadata syscalls per commit group; never add artificial timers when non-blocking socket drain already coalesces concurrent writers.
- **Caching & invalidation**: When caching resolved plans, decoded `catalog.Table` schemas or GUC reply headers across statements/portals, tie invalidation explicitly to schema revision, `search_path`, role, savepoint rollback (`ROLLBACK TO`), `DISCARD` and `RESET ALL`.

## 3. Blood hot-path mechanics in Zerolith DB

Blood has no GC and no hidden copy-on-write refcounting on `Vec`, `str` or `buf<T>`, but value bindings and enum matches copy owned trees when moved or rebound:

- **Avoid conditional AST/struct deep copies**: Blood parameters borrow by default (`fn f(stmt: Statement)` borrows without retain/clone). Writing `let s = if cond { borrowed_stmt } else { other_stmt }` or matching by value on recursive/fat structs (`parser.Statement`, `catalog.Table`, `std.json.Value`) emits deep clones (`__blood_retain_*` / `__blood_drop_*`). Dispatch to helper functions taking borrowed parameters instead.
- **Encode borrowed slices directly**: Pass `[u8]` or borrowed slice views (`view_of()`) into `pkg/pgcodec`, `pkg/wal/frame.blood` and `pkg/commit` append buffers instead of `.clone()`ing entries or wrapping temporary `Vec` allocations.
- **Reuse buffers across rows and frames**: Allocate `std.bytes.Bytes` or scratch `Vec` outside per-row / per-message loops and `.clear()` between iterations. Avoid `std.json` encode/decode on per-row DML/SELECT hot paths; decode catalog JSON once per schema version.

## 4. Scale pre-implementation design to change risk

- **Docs, comments or tiny localized bug fixes**: No ceremony; verify the existing owner and add a minimal regression test.
- **New SQL features, data structures, storage/transaction paths or multi-agent parallel waves**: Record a brief Design Brief on the linked GitHub Issue before writing engine code:
  1. **Goal / Symptom** (exact PostgreSQL 18 behavior or measured bottleneck).
  2. **AEL Target & Invariant** (`tools/verify before <target>`).
  3. **Execution Path & Single Owner** (which `pkg/*` owns the logic; which sibling paths or existing helpers are reused; what common types/helpers parallel tracks share upfront).
  4. **Cumulative Cost & Tradeoffs** (time/memory/syscall scaling, hot-path borrow plan, and why the main alternative was rejected).
  5. **Verification Plan** (counterexample/negative control, product test, and complexity or benchmark check).
