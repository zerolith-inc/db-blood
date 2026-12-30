# Zerolith DB documentation

Start with the [branch demo](../README.md#try-a-branch) or [run the local SQL server](../README.md#try-sql).
The [milestones](milestones.md) track which acceptance criteria have passed on the engine.
The [Phase 1 specification](phase-1.md) also describes planned features.

## How the local engine works

```mermaid
flowchart TD
    client["psql or libpq"] --> wire["PostgreSQL protocol on loopback"]
    wire -->|main| executor["SQL executor"]
    direct["Direct SQL tests"] -->|selected branch| executor
    executor --> tx["Transactions and locks"]
    tx --> branches["Branch history and snapshots"]
    demo["Branch demo"] --> branches
    branches --> log["Write-ahead log"]
    branches --> runs["Shared immutable sorted runs"]
```

A fork records the parent's commit position. Later writes on either branch
produce separate changes. Reads follow the selected branch back to its fork
point, so a parent update cannot change what the child inherited. A deletion
on the child hides the inherited value there. The parent can still read it.

- [Local storage](local-kv.md), [branches and diffs](branch-kv.md), [key order](key-order.md) and [record validation](storage-records.md)
- [Transaction schedules](transaction-schedules.md), [fork ordering](fork-order.md), [recovery after a fork](fork-recovery.md) and [WAL recovery](recovery-order.md)
- [SQL execution](verification-map.md#m5-branching-and-ddl), [client connections](verification-map.md#m6-local-connections) and [portal lifetimes](pgwire-portals.md)

## What Phase 1 requires

- [PostgreSQL compatibility](postgres-compatibility.md), [client comparisons](compatibility-checks.md) and [ORM reference workloads](orm-reference.md)
- [Agent workspaces and reviewed changes](agent-work.md), [write budgets](logical-meter.md) and [authorization on retries](authority-retry.md)
- [Archive recovery](archive-gc.md) and [replicated commits](quorum.md)

## Work on the engine

See the [next engine design](next-engine.md) for the Rust decision, proposed execution
and storage boundaries, and the first comparison with the current engine.

Follow the [contribution guide](../CONTRIBUTING.md), [engine architecture map](architecture.md)
and [preflight](preflight.md) before changing behavior. The [development guide](development.md)
lists build commands and maps each contract to its evidence.

- [Engine design assessment](design-assessment.md) and [performance requirements](design-assessment.md#performance-review)
- [Verification coverage](verification-map.md) and [how to choose a check](verification-tools.md)
- [Branch reference model](branch-oracle.md), [native process checks](native-probe.md), [Apalache](apalache.md), [SQLancer](sqlancer.md) and [Elle](elle.md)
- [Review procedure for maintainers](review.md) and [private security reports](../SECURITY.md)
