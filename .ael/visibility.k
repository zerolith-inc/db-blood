import ael
import ael.ref
import ael.impl

ael.Requirement("fork_visibility") {
    title = "Fork snapshot visibility"
    statement = "A child reads its fork-time value until a local write or deletion overrides that value."
}

ael.Invariant("delete_hides_base") {
    title = "Deletion masks inherited data"
    statement = "An explicit child deletion hides every inherited value until the child writes another value."
    scope = [ref.component("visibility")]
}

ael.Invariant("snapshot_isolation") {
    title = "Stable fork snapshot"
    statement = "Parent writes after the fork leave every read on the child unchanged."
    scope = [ref.component("visibility")]
}

ael.Component("visibility") {
    title = "Branch visibility fixture"
    statement = "The reference fixture resolves a single key from a fixed snapshot and one child overlay."
    satisfies = [ref.requirement("fork_visibility")]
    preserves = [ref.invariant("delete_hides_base"), ref.invariant("snapshot_isolation")]
}

impl.Bind(ref.component("visibility")) {
    owns = [impl.glob("crates/verification/src/**"), impl.glob("fuzz/fuzz_targets/**")]
    code = [impl.symbol("visible", file = "crates/verification/src/lib.rs")]
}

impl.Bind(ref.invariant("snapshot_isolation")) {
    verified_by = [
        impl.file("fuzz/fuzz_targets/visibility.rs", purpose = "Compare nested fork reads with eager copies after every operation."),
        impl.file("formal/Visibility.tla", purpose = "Check ParentIsolation after each parent write."),
        impl.file("formal/Visibility.cfg", purpose = "Enable the fork and isolation properties."),
        impl.symbol("fork_during_publication", file = "crates/verification/src/tests.rs"),
        impl.file("crates/verification/src/tests.rs", purpose = "Exercise arbitrary parent and child action sequences inside the proptest macro.")
    ]
}

impl.Bind(ref.invariant("delete_hides_base")) {
    verified_by = [
        impl.file("crates/verification/src/lib.rs", purpose = "Pin the inline Verus postcondition and its proof target in this small reference fixture."),
        impl.file("tools/verus", purpose = "Require a Verus proof of the fork_visibility postcondition on the Rust implementation."),
        impl.file("fuzz/fuzz_targets/visibility.rs", purpose = "Exercise deletions and subsequent writes on ancestors."),
        impl.file("formal/Visibility.lean", purpose = "Prove deletion hides every base and generate executable cases."),
        impl.file("formal/Visibility.tla", purpose = "Check DeleteHidesBase after every reachable transition."),
        impl.file("formal/Visibility.cfg", purpose = "Include the deletion invariant in the TLC run."),
        impl.file("tools/postgres", purpose = "Compare Lean results with physical SQL row deletion."),
        impl.symbol("lean_vectors", file = "crates/verification/src/tests.rs"),
        impl.symbol("visibility_laws", file = "crates/verification/src/lib.rs")
    ]
}

ael.Decision("separate_snapshot_and_overlay") {
    title = "Separate snapshot and overlay"
    statement = "The model distinguishes an untouched child key from an explicitly deleted child key."
    rationale = "A missing override falls through to the fork snapshot. Reclaiming a tombstone while the inherited value remains visible resurrects deleted data."
    motivated_by = [ref.invariant("delete_hides_base")]
    governs = [ref.component("visibility")]
}
