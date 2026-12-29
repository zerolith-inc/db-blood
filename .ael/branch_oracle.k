import ael
import ael.ref
import ael.impl

ael.Flow("branch_oracle_cases") {
    title = "Compare committed branch histories with complete copies"
    statement = "After each operation compare a parent-linked delta history with independent full copies at every accessible cut, named pin and open reader. Compare live endpoints and their latest shared cut by identity, even when the values agree."
    description = "Use a single database, committed row and schema edits, database-wide version selectors and explicit expiry. Compare local Blood KV with eager copies across process restarts. SQL schema, physical indexes and concurrent sessions still need separate checks."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("branches").operation("changes")) { action = "Replace a column under its old name and edit a keyed row. Require distinct column identities and exact before and after row images." },
        ael.Step(ref.component("branches").operation("diff")) { action = "Edit both descendants, then revert one edit. Require the latest common cut by identity and omit the reverted difference." },
        ael.Step(ref.component("branches").operation("drop")) { action = "Drop trial, recreate its name and retry a write to the old ID. Reject it without touching the replacement. Refuse to drop main." },
        ael.Step(ref.component("branches").operation("fork")) { action = "Create a child before the parent update uploads. Require the captured parent rows and no later parent changes." },
        ael.Step(ref.component("branches").operation("pin")) { action = "Acquire a reader, release its named pin and retry opening it. Keep the reader and reject the new open." },
        ael.Step(ref.component("branches").operation("reclaim")) { action = "Expire an old cut with a live descendant. Reclaim and read the descendant using its original parent state." },
        ael.Step(ref.component("branches").operation("resolve")) { action = "Advance only main after creating trial. Resolve trial at that database position to its own last state, excluding the main update." },
        ael.Step(ref.component("branches").operation("restore")) { action = "Restore the retained pin after source deletion. Require a fresh writable ID and unchanged existing heads." },
        ael.Step(ref.component("branches").operation("snapshot")) { action = "Pin the first version, update its source and check the original schema and rows across reads. Reject a pre-creation cut." },
        "Fork trial from main with items (1,base) and (2,keep). Update row 1 and add parent_only on main. Delete row 1, change row 2 and add child_only on trial. Pin trial, fork leaf and advance trial. Also fork its retained earlier version.",
        "Create trial at position 1 and change only main at 2. Fork trial through 2 before and after a later trial edit. Both forks and a named pin through 2 must select trial at 1, with the original rows and schema. Reject pre-creation, uncommitted, future and expired positions. Reject explicit fork and pin at an expired position even when that position still supplies the current head. Permit implicit head access. Expiry must not revoke a named pin or prevent resolving a later retained position on an unchanged branch.",
        "Reject dropping the reserved main identity both alone and with descendants. Preserve every name, head, pin and reader on rejection.",
        "Drop trial, reuse its name with a fresh identity and reject commits to the retired identity. Restore the pin to a new writable branch, release it during a read, reject new uses and preserve the reader. Reject occupied names and unavailable cuts without changing any view.",
        "Compare empty and populated user schemas on both descendants. Emit each new schema in name order before dependent relations, preserving independent same-name creations. Omit inherited, rolled back and post-snapshot schemas.",
        "For each ordered pair of live heads, compare the latest common cut and both sets of net changes by stable schema identity and primary key. Match old and new values, omit reversions and replay each side from the base. Exercise divergent edits and replacement of a schema object under the same name.",
        "Enumerate the 27 combinations in which parent, child and grandchild independently keep, update or delete the same inherited row. Drop the child and check the remaining comparison after collection.",
        "Expire ordinary history and collect unreachable deltas. Preserve transitive dependencies of live descendants, snapshots and readers until the last reference disappears. Require actual reclamation of unreachable history. Repeat through 100 successive forks with intermediate drops.",
        "In the native local KV, commit two keys on main and fork from the WAL before flush. Require metadata-only fork, frozen inheritance, a child deletion and empty values. Check all live point and ordered range reads and both sides of every diff against independent copies.",
        "Compare the live rows after each of the native branch actions with a PostgreSQL bytea table per branch, materializing a separate copy at every fork and pin. Require exact binary keys, empty values, tombstones and order after each reopen.",
        "Pin the child, fork a grandchild, modify and drop the child, restore the pin, expire ordinary history and checkpoint. Preserve the deletion, the exact latest common base and the unchanged parent run across a second checkpoint. Physically reclaim the retired private edit.",
        "Admit an unbounded branch at 10. After clock correction write and install a deadline of 3 at time 2. A pure lookup with the stale admission fails without observing a new time. Permit fresh admission at 2 across restart. After actual admission at 3 fails, deny admission at 2 even after another restart.",
        "With an admitted branch expiring at 3, reduce the reported free blocks to zero. Deny fresh admission at 3 and again at 2, including after restart. Advance only the durable clock. Repeat with two deadlines across checkpoint and a lost sync reply. Fence the uncertain handle and recover the synced deadline.",
        "After the last write on a branch with a deadline, run only checkpoints. Keep pending retirement at the inclusive history boundary. Once the deadline is older, record one retirement and reclaim unreachable private runs. Preserve independent child, snapshot and reader cuts across collection and recover the durable cuts after restart.",
        "Interrupt fork after log sync and checkpoint before and after durable manifest publication. Recover twice, reject a concurrent opener and continue writing. Reject a journal from a different checkpoint of the same database generation, missing required runs or journal and damaged manifests without falling back to older state.",
        "Vary the order and targets of native KV operations from the live catalog. Compare the resulting views and two-sided diffs with eager copies across expiry, collection and reopen. Keep failing inputs for replay.",
        "Prove that trimming shadowed edits between protected cuts preserves lookup and both net differences for a fixed common base, including deletion over a present ancestor.",
        "Exhaust space staging a checkpoint or stop just after durable publication, then interrupt recovery on either side of WAL sync. Distinguish the selected generation by the next committed version. Restore the pinned deletion and recover a subsequent write with a lost response.",
        "Require distinguishing examples for a moving parent cut, a missing deletion, loss of a reader during collection and selection of an older common cut with identical contents."
    ]
    satisfies = [ref.requirement("fork_visibility"), ref.requirement("branch_history")]
    preserves = [ref.invariant("branch_cut"), ref.invariant("historical_views"), ref.invariant("reachable_history")]
}

impl.Bind(ref.flow("branch_oracle_cases")) {
    verified_by = [
        impl.file("formal/branch_oracle.py", purpose = "Replay deterministic committed histories through complete copies and parent-linked deltas, compare all retained views and two-sided diffs, and detect injected errors."),
        impl.file("formal/postgres/branch_rows.py", purpose = "Replay fourteen durable native actions against full PostgreSQL table copies."),
        impl.file("formal/branch_stateful.py", purpose = "Generate state-dependent branch histories and compare the native observations against eager copies."),
        impl.file("stateful.blood", purpose = "Run generated histories through the local Database and report observable views."),
        impl.file("branchcheck.blood", purpose = "Observe one durable branch action per process through the public local Blood database API."),
        impl.file("pkg/host/space_tests.blood", purpose = "Reject clock rollback over branch deadlines when normal archive admission has stopped, including after WAL recovery."),
        impl.file("pkg/branches/managed_tests.blood", purpose = "Distinguish stale admission from a new clock observation. Check retirement and physical collection by checkpoint alone while retaining separately pinned cuts."),
        impl.file("pkg/branches/database_tests.blood", purpose = "Hold a reader over release, expiry and reclamation, recover the restored branch and independent writes, and retain a deletion through 100 successive forks."),
        impl.file("tools/verify", purpose = "Run the release-mode branch process against the independent oracle in the KV suite."),
        impl.file("formal/branch_process.py", purpose = "Generate local KV expectations with eager copies, check resurrection and common-base counterexamples, and drive the native crash and storage checks.")
    ]
}
