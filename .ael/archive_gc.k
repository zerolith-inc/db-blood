import ael
import ael.ref
import ael.impl

ael.Flow("archive_gc_cases") {
    title = "Restore and collect across a manifest change"
    statement = "A cold restore follows only the published root. Collection must protect its transitive dependencies and those of every retained old cut, including a pin admitted after marking."
    description = "Finite object graph for archive_interruption_cases and the run accounting example in workspace_protection_cases. Atomic publication and detectable object damage are assumptions. Real object I/O, commit evidence, codecs, leases and capacity enforcement still require product tests."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("branches").operation("checkpoint")) { action = "Publish a checkpoint with one referenced object missing. Require no advance of the recoverable position until all dependencies exist." },
        "Before staging a local checkpoint, verify the selected manifest, its runs and the complete open log against the database and durable head. Recheck the selector and both generations at publication and collection, including their locked directory and WAL bindings. On a mismatch stop and preserve the files for recovery.",
        "Stop immediately after switching checkpoints. While a prior receipt remains, require its exact verified origin and the matching installed carry including any pending link, even after unlinking the prior WAL. Preserve both generations on mismatch before repair or republication. Permit an unarchived predecessor and publication after verified retirement.",
        "Keep the identity of one writer-pinned archive across multiple rotations. Before collection, compare every surviving selector, WAL and head with that cut. Allow interrupted cleanup and refuse an unrelated older journal even under the same database ID.",
        "Retire validated temporary receipts while the selected WAL still proves their origin. Stop after switching with a different installed receipt or none, and recover after removing the retired WAL. Before publication, reject an installed carry from another checkpoint even if the selector has not yet been staged.",
        "Before recovery, archive admission or receipt retirement, require an installed cutover or complete staged next selector to identify every complete unpublished carry. Matching tokens alone are insufficient. Validate selected temporary receipts against the selected manifest and decoded WAL before removing a predecessor, including after its WAL is gone. Preserve all evidence on refusal.",
        "Permit interrupted prefixes and zero-filled temporary writes. Durably remove unpublished receipts before deleting the last manifest witness. Interrupt cleanup, reopen and reuse the generation with a different checkpoint without leaking old staging.",
        "Publish G covering position 1 with WAL through 2. Prepare competing replacements A and B from G covering 2, with an update at 3 and a deletion at 4. Keep local commit 5 outside the archive. Inspect every subset of a replacement's uploads, a torn manifest, an upload retry and a lost publication reply. Only a complete validated publication advances 2 to 4. Reject the stale writer in either order.",
        "At each boundary restore cold and compare the reported position and ordered rows. Reject a discontinuous, repeated, reordered or uncommitted WAL suffix. Remove or damage each required object in turn. Refuse incomplete restoration even with the previous generation available. Abort collection when live dependencies cannot be established.",
        "Check the manifest against independent checkpoint coverage and immutable dependency identities. Reject claiming coverage through 3 and starting replay at 4 when the checkpoint covers only 2. Substitute a directory, run, catalog or WAL record under the same generation. Refuse publication, restore and collection even if the final scan would agree.",
        "Clean up the losing rewrite while retaining the winner, a child and a reader of G. Exercise both release orders and revalidate both a late direct pin and a late child reaching G indirectly before deletion. Preserve shared data and required WAL. Reclaim obsolete objects after the last release.",
        "Charge one 10-byte shared run and one 3-byte private run once. For the two owners require 13 and 10 referenced bytes, 3 and 0 marginal bytes. A separate reader of the private run reduces the first marginal value to zero. Distinguish release from completed deletion.",
        "Require distinct counterexamples for faulty publication, WAL validation and collection under the same checks."
    ]
    satisfies = [ref.requirement("shared_storage"), ref.requirement("recover_committed_prefix"), ref.requirement("branch_history")]
    preserves = [ref.invariant("restorable_root"), ref.invariant("reachable_history"), ref.invariant("layout_independence")]
}

impl.Bind(ref.flow("archive_gc_cases")) {
    verified_by = [
        impl.file("pkg/commit/cutover_tests.blood", purpose = "Recover a switched journal before and after WAL unlink, republish after retirement and distinguish held scratch from a valid divergent history across two rotations."),
        impl.file("pkg/commit/rotation_staging_tests.blood", purpose = "Interrupt rotation with valid temporary receipts distinct from the installed one and exchange unpublished carries before a selector exists."),
        impl.file("pkg/commit/generation_admission_tests.blood", purpose = "Exchange same-token carries without a witness, corrupt selected staging before retirement and interrupt cleanup before reusing the generation."),
        impl.file("formal/archive_gc.py", purpose = "Enumerate durable upload subsets, validate replay and trace retained objects through publication, damage, pin races and run accounting. Detect faulty rules on the same examples.")
    ]
}
