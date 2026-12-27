import ael
import ael.ref
import ael.impl

ael.Flow("branch_oracle_cases") {
    title = "Compare committed branch histories with complete copies"
    statement = "After each operation compare a parent-linked delta history with independent full copies at every accessible cut, named pin and open reader. Compare live endpoints and their latest shared cut by identity, even when the values agree."
    description = "Use a single database, committed row and schema edits, exact branch versions and explicit expiry. This checks logical models before Blood integration. Physical indexes, wall-clock selectors, concurrency and recovery need separate checks."
    mode = "pipeline"
    steps = [
        "Fork trial from main with items (1,base) and (2,keep). Update row 1 and add parent_only on main. Delete row 1, change row 2 and add child_only on trial. Pin trial, fork leaf and advance trial. Also fork its retained earlier version.",
        "Drop trial, reuse its name with a fresh identity and reject commits to the retired identity. Restore the pin to a new writable branch, release it during a read, reject new uses and preserve the reader. Reject occupied names and unavailable cuts without changing any view.",
        "For each ordered pair of live heads, compare the latest common cut and both sets of net changes by stable schema identity and primary key. Match old and new values, omit reversions and replay each side from the base. Exercise divergent edits and replacement of a schema object under the same name.",
        "Enumerate the 27 combinations in which parent, child and grandchild independently keep, update or delete the same inherited row. Drop the child and check the remaining comparison after collection.",
        "Expire ordinary history and collect unreachable deltas. Preserve transitive dependencies of live descendants, snapshots and readers until the last reference disappears. Require actual reclamation of unreachable history. Repeat through 100 successive forks with intermediate drops.",
        "Require distinguishing examples for a moving parent cut, a missing deletion, loss of a reader during collection and selection of an older common cut with identical contents."
    ]
    satisfies = [ref.requirement("fork_visibility"), ref.requirement("branch_history")]
    preserves = [ref.invariant("branch_cut"), ref.invariant("historical_views"), ref.invariant("reachable_history")]
}

impl.Bind(ref.flow("branch_oracle_cases")) {
    verified_by = [
        impl.file("formal/branch_oracle.py", purpose = "Replay deterministic committed histories through complete copies and parent-linked deltas, compare all retained views and two-sided diffs, and detect injected errors.")
    ]
}
