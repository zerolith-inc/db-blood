# Requirements for the Rust engine

[Decision](../.ael/next_engine.k) · [Scope](https://github.com/zerolith-inc/db/issues/228)

The Rust engine starts with two sources of requirements. Everything else is open for design.

## Compatibility with upstream PostgreSQL

Existing PostgreSQL applications should be able to connect with their drivers and ORMs, inspect and migrate schemas, run queries and use transactions without application changes. Use PostgreSQL 18 itself to resolve questions about protocol behavior, SQL results, errors and transaction effects. The current Zerolith implementation and its list of supported cases do not define compatibility.

## What users need from Zerolith features

- **Branches and history.** Start independent work from a consistent point in time, compare changes, revisit earlier states and restore them.
- **Customer isolation.** Run separate customer environments in one database. Keep each customer's data, metadata and history private and allow customers' data to be moved independently.
- **Agent workspaces.** Give an agent temporary, limited access to an isolated workspace. Mask sensitive data, limit the impact of changes and review the result before explicitly approving publication or discarding the work.
- **Schema rollout.** Introduce a change gradually across customer branches and contain failures without losing customer writes.
- **Application development.** Let applications manage and use branches programmatically and combine relational data with graph, text and vector search under the same access restrictions.

For example, a developer must be able to edit a branch without changing production. How the developer requests the branch, how the database represents it and how the operation is measured are new design questions.

## Scope of the existing specifications

The [Phase 1 guide](phase-1.md) describes the Blood product. Its commands, APIs, detailed rules, deployment profiles, storage formats, performance targets, tests and release criteria stay with that implementation. The Rust design has no obligation to reproduce them or migrate existing Zerolith installations. Any new choices in these areas need their own justification.
