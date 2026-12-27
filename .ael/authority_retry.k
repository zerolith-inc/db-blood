import ael
import ael.ref
import ael.impl

ael.Flow("authority_retry_cases") {
    title = "Recover management results without restoring expired access"
    statement = "Across one leadership change, retry two committed fork requests while retiring and reusing the branch name. Check authority again for each answer, fetch and write commit."
    mode = "pipeline"
    steps = [
        "In one database a principal forks trial from main as A. Lose the response. A second request ID records a duplicate-name conflict. Grant SQL access to A separately. Queue two one-row fetches against A and leave a write on another connection pending.",
        "Interleave revocation of the principal's management and SQL grants, retirement of A, creation of B as trial by an administrator, and loss of the leader. Refuse new service during recovery. Restore the agreed grants, identities and both request records before serving.",
        "Deny even a known retry while management permission is absent. Restore only management rights for the original fork requests. Return A for the identical retry, the recorded duplicate even when the name is free and a conflict for changed arguments. Do not repeat the effect or renew SQL access. Retry a separate administrator drop resolved to A before first delivery. Never retire B.",
        "Allow an executing fetch to finish only its pinned batch on A. Require fresh checks on the queued fetch and at write commit. Refuse both after revocation or retirement, including after reauthorization for management and recovery."
    ]
    satisfies = [ref.requirement("agent_branches"), ref.requirement("recover_committed_prefix")]
    preserves = [ref.invariant("scope_binding"), ref.invariant("request_identity"), ref.invariant("replicated_prefix")]
}

impl.Bind(ref.flow("authority_retry_cases")) {
    verified_by = [
        impl.file("formal/AuthorityRetry.tla", purpose = "Interleave two recorded requests, one grant loss, partial reauthorization, two identities, one failover, a pinned portal and a pending write."),
        impl.file("formal/AuthorityRetry.cfg", purpose = "Check recovered state, request answers, immutable targets, fetch boundaries and write decisions."),
        impl.file("formal/negative/authority_retry.py", purpose = "Require a reachable combined schedule and counterexamples to faulty transitions under the same TLC checks.")
    ]
}
