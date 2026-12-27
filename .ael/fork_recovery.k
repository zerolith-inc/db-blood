import ael
import ael.ref
import ael.impl

ael.Flow("fork_recovery_cases") {
    title = "Recover a fork ordered across transactional DDL"
    statement = "After a local restart the child inherits the parent schema, row and secondary index at the fork's position in the recovered commit order. Neither a private change nor a later parent commit can enter that cut."
    description = "One default fork F and one parent batch P on intact local media. The model starts at complete log records. Replay on Blood with real locks, WAL, catalog and scan plans remains pending."
    mode = "pipeline"
    steps = [
        "On main commit items(id integer primary key, v integer not null) with (1,10) and an index on v. In one transaction add a nullable integer column extra, then set v to 11 for id 1. Commit both changes together or roll back after either statement.",
        "From another session fork trial without a version selector. Order F before, between or after the private statements, after rollback, or after P. Exercise both P,F and F,P with independent or grouped synchronization. Publish only synchronized records in order. Allow either response to be lost.",
        "Crash before and after synchronization, publication and success. Retain every synchronized record and any contiguous prefix of the unsynchronized tail. Synchronize the surviving records before replay. Interrupt replay after the first record and restart again with no new writes. Do not serve a partial replay.",
        "After recovery require main to have extra and v=11 exactly when P survived. Require trial exactly when F survived. Only P,F gives trial extra and v=11. F alone and F,P give trial the original row and no extra. Compare catalog columns, a table scan and index probes for both values on each live branch. Observe through fresh statements after any conflicting locks release."
    ]
    satisfies = [ref.requirement("fork_visibility"), ref.requirement("recover_committed_prefix")]
    preserves = [ref.invariant("branch_cut"), ref.invariant("atomic_batch"), ref.invariant("durable_before_ack"), ref.invariant("local_replay_prefix")]
}

impl.Bind(ref.flow("fork_recovery_cases")) {
    verified_by = [
        impl.file("formal/ForkRecovery.tla", purpose = "Order a fork across private DDL and an indexed update, interrupt local publication and replay the surviving ordered records."),
        impl.file("formal/ForkRecovery.cfg", purpose = "Check atomic parent state, fork visibility, recovered cuts and durable publication order."),
        impl.file("formal/negative/fork_recovery.py", purpose = "Require reachable recovery outcomes and TLC counterexamples for faulty transitions using the same model and checks.")
    ]
}
