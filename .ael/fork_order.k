import ael
import ael.ref
import ael.impl

ael.Flow("fork_order_cases") {
    title = "Fork the live head across a two-row transaction"
    statement = "A default fork inherits both changes exactly when the parent commit precedes fork publication in database order. The request and the commit response are separate from those publication points."
    description = "Replay through real SQL sessions and branch creation on Blood remains pending. The model covers two rows without schema, indexes or recovery."
    mode = "pipeline"
    steps = [
        "Start each case with committed accounts(id integer primary key, v integer not null) rows (1,10), (2,20) on main. Use separate READ COMMITTED sessions for the parent writer, parent observer and child. Compare all rows in id order.",
        "BEGIN on main. Set v to 11 for id 1, then 21 for id 2 in separate statements. Only the writer sees the tentative changes. Commit both or roll back after zero, one or two updates.",
        "Use independent barriers for accepting a fork request, publishing its child and publishing a parent commit. Record the actual order. Fork before either update, between updates, after both tentative updates, after rollback and after commit.",
        "Require (10,20) on a child published before commit or with an aborted writer. Require (11,21) when commit publishes first, including between fork request and publication and before commit acknowledgement. Never inherit a mixed pair.",
        "After fork, commit one child edit setting either row to 99 or deleting it. Exercise both keys and both operations in separate runs, before and after parent resolution. Preserve the other inherited row, the parent writer's view and all committed parent rows. Recheck both branches after every publication and rollback."
    ]
    satisfies = [ref.requirement("fork_visibility"), ref.requirement("read_committed")]
    preserves = [ref.invariant("branch_cut"), ref.invariant("atomic_batch"), ref.invariant("statement_view")]
}

impl.Bind(ref.flow("fork_order_cases")) {
    verified_by = [
        impl.file("formal/ForkOrder.tla", purpose = "Interleave one parent transaction, fork request and publication, commit acknowledgement and one child update or deletion."),
        impl.file("formal/ForkOrder.cfg", purpose = "Check private and published rows, fork order, the fixed cut and independent child writes.")
    ]
}
