import ael
import ael.ref
import ael.impl

ael.Invariant("masked_lineage") {
    title = "Masked data starts an independent lineage"
    statement = "A masked workspace and every descendant, checkpoint and restore sees only the sanitized result and subsequent local changes. No ordinary ancestry or restore path leads back to raw data. No masked lineage can participate in approval or seed a customer template."
    scope = [ref.component("branches"), ref.component("control"), ref.component("storage")]
}

ael.Operation(ref.component("control"), "masked_copy") {
    title = "Provision a masked workspace"
    interface = ref.interface("branch_api")
    statement = "POST /masked-branches or zerolith branch mask NAME --from SOURCE --policy FILE [--ttl SECONDS] creates an isolated sanitized root under the management request contract."
    description = "Derive the policy revision from the canonical rules and optional revision label, independent of rule order, request ID and destination name. Return the revision in the receipt."
    pre = ["Require a database administrator with complete source export, fork and destination creation rights within the same database and protection scope. Resolve one retained cut, schema and explicit policy revision. Do not grant the recipient access to the source."]
    post = [
        "For every included table require explicit column rules keyed by stable identity and type. Support explicit keep, typed constant, NULL and consistent synthetic replacement per equivalence group. No implicit keep. Reject missing rules, changed types, extra columns, unsupported dependencies, invalid defaults or inconsistent foreign key mappings. Do not expose the mapping.",
        "Build privately from that cut. Rewrite values before exposing any rows, rebuild indexes, generated values, constraints and statistics solely on sanitized data. Recreate only reviewed metadata and safe defaults, with independent sequences. Never inherit raw runs, historical cuts, credentials, grants, comments, cached results, audit payloads or private export staging. Validate output types, lengths, uniqueness, referential integrity and checks before atomic publication.",
        "Allow a full rewrite for this operation. Keep ordinary copy-on-write forks unchanged. Publish a fresh root, immutable masked-origin marker and policy revision together, then grant access separately. A failed or interrupted build publishes no branch, cleans private staging upon recovery and never returns original values in diagnostics.",
        "Propagate the marker across fork, snapshots, restore, compaction, restart, failover and source deletion. Permit diffs only inside the sanitized lineage under ordinary authorization. Reject masked derivatives as review source or target regardless of protection. Only privileged provisioning records can refer to the original cut. Masking does not promise anonymity of deliberately retained values, counts or relationships."
    ]
    preserves = [ref.invariant("masked_lineage"), ref.invariant("scope_binding"), ref.invariant("request_identity")]
}

ael.Operation(ref.component("control"), "explain_work") {
    title = "Explain changes and storage ownership"
    interface = ref.interface("branch_api")
    statement = "Expose scoped row provenance and retained bytes, and use named snapshots as agent checkpoints."
    description = "Return unavailable for a visible row with pruned or inaccessible attribution without identifying its origin. In retention accounting count only installed run files as physical. Report the logical encoded size of all retained runs as an estimate, and the WAL and checkpoint directory as recovery dependencies."
    post = [
        "GET /branches/{id}/origin or zerolith branch origin NAME --table TABLE --key JSON [--at CUT] resolves a stable primary key at a permitted cut. Return latest committed logical mutation, version, transaction, authenticated principal and optional authenticated agent and run. Distinguish caller labels. For approved changes include the approval and original change where authorized. Omit writes rolled back, retries, compaction and re-encoding. A masked root starts new provenance.",
        "Require history and current row access. Return the same absent result for invisible and absent keys. Return unsupported_key without an unambiguous primary key. Return unavailable for pruned or inaccessible attribution, never guess from current ownership. Do not expose raw SQL or prior values. An inherited row keeps its permitted attribution across fork and restore. Suppress inaccessible template and out-of-scope provenance.",
        "GET /storage/retention or zerolith status --retention returns a database administrator one accounting cut per storage tier with physical bytes counted once per stored copy. Identify live heads, windows, snapshot and reader pins, reviews, descendants, diff bases and recovery dependencies. Report referenced bytes separately from marginal bytes released by removing one removable root. Shared bytes can have zero marginal cost for each individual owner. Separate estimates, reclaimable bytes and completed physical deletion.",
        "Use snapshot create --from and branch create --snapshot for checkpoints and retry. Require the existing export and creation rights in the same database and protection scope. Capture committed state only, never rewind a live head, never grant authority, renew a budget or extend credentials on restoration."
    ]
    preserves = [ref.invariant("reachable_history"), ref.invariant("scope_binding"), ref.invariant("masked_lineage")]
}

ael.Flow("workspace_protection_cases") {
    title = "Verify masking, attribution and retention"
    statement = "Exercise authorized views, descendants and storage accounting through restart and reclamation."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("control").operation("explain_work")) { action = "Compare a scoped edit with its named checkpoint. Require the correct origin and exclude unrelated customer scopes. Remove checkpoint permission. Refuse subsequent provenance reads through the old ID." },
        ael.Step(ref.component("control").operation("masked_copy")) { action = "Restore a descendant of a masked branch. Require masking to survive restoration and prohibit approval into main. Retry creation with the same request ID, then revoke access. Require one masked ID and no later disclosure." },
        "Prepare two input copies differing only in a replaced value. Compare sanitized SQL results, index scans, COPY, visible catalogs and generated values for fixed replacement and schema. Reject an omitted column, unique collision and interrupted transformation. Reject a cross-root diff and an approval after snapshot, restore and fork.",
        "Update one row, abort a second update, compact, checkpoint, drop, restore and check origin. Include denied access, no primary key, lost attribution and two agents reusing a label.",
        "Pin one 10-byte run from two roots, with one private 3-byte run on the first. Require 13 physical bytes, 13 and 10 referenced, 3 and 0 individually releasable in the absence of other dependencies. Hold the private run via a reader and require zero immediately releasable. Repeat after reader release and GC."
    ]
    satisfies = [ref.requirement("reviewed_work"), ref.requirement("branch_history")]
    preserves = [ref.invariant("masked_lineage"), ref.invariant("reachable_history"), ref.invariant("scope_binding"), ref.invariant("request_identity")]
}

impl.Bind(ref.flow("workspace_protection_cases")) {
    verified_by = [
        impl.file("formal/workspace_protection_process.py", purpose = "Reject invalid policies and cross-scope operations and inspect a restored, forked and imported masked root with its policy revision and label."),
        impl.file("formal/agent_work_process.py", purpose = "Query SQL and approval provenance and local storage ownership over the management socket.")
    ]
}

impl.Bind(ref.invariant("masked_lineage")) {
    verified_by = [
        impl.file("formal/ha_server.py", purpose = "Mask main on the replicated log and refuse its review in both directions after promotion and S3 restore."),
        impl.file("pkg/executor/portable_tests.blood", purpose = "Keep the mask policy through import, fork, checkpoint and another export, even from the empty version before the import."),
        impl.file("pkg/branches/decision_tests.blood", purpose = "Preserve independent masked ancestry through pruning and repeated recovery."),
        impl.file("formal/workspace_protection_process.py", purpose = "Exercise local SQL and administrator operations against a release server across SIGKILL."),
        impl.file("formal/local_portable.py", purpose = "Map a parent key and its foreign key through one synthetic group, refuse dangling references, unique collisions, CHECK violations and rules on generated columns, and keep the policy through export and import."),
        impl.file("formal/Masked.als", purpose = "Check bounded inheritance, raw reachability and exclusion from approval for fork and restore descendants.")
    ]
    unverified = [impl.Gap { reason = "Verify interrupted full rewrites and remote reclamation on Blood." }]
}
