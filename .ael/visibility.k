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
    owns = [impl.glob("verification/rust/crates/verification/src/**"), impl.glob("verification/rust/fuzz/fuzz_targets/**")]
    code = [impl.symbol("visible", file = "verification/rust/crates/verification/src/lib.rs")]
}

impl.Bind(ref.invariant("snapshot_isolation")) {
    verified_by = [
        impl.file("verification/rust/fuzz/fuzz_targets/visibility.rs", purpose = "Compare nested fork reads with eager copies after every operation."),
        impl.file("formal/Visibility.tla", purpose = "Check ParentIsolation after each parent write."),
        impl.file("formal/Visibility.cfg", purpose = "Enable the fork and isolation properties."),
        impl.symbol("fork_during_publication", file = "verification/rust/crates/verification/src/tests.rs"),
        impl.file("verification/rust/crates/verification/src/tests.rs", purpose = "Exercise arbitrary parent and child action sequences inside the proptest macro.")
    ]
}

impl.Bind(ref.invariant("delete_hides_base")) {
    verified_by = [
        impl.file("verification/rust/crates/verification/src/lib.rs", purpose = "Pin the inline Verus postcondition and its proof target in this small reference fixture."),
        impl.file("verification/rust/tools/verus", purpose = "Require a Verus proof of the fork_visibility postcondition on the Rust implementation."),
        impl.file("verification/rust/fuzz/fuzz_targets/visibility.rs", purpose = "Exercise deletions and subsequent writes on ancestors."),
        impl.file("formal/Visibility.lean", purpose = "Prove deletion hides every base and generate executable cases."),
        impl.file("formal/Visibility.tla", purpose = "Check DeleteHidesBase after every reachable transition."),
        impl.file("formal/Visibility.cfg", purpose = "Include the deletion invariant in the TLC run."),
        impl.file("tools/postgres", purpose = "Compare Lean results with physical SQL row deletion."),
        impl.symbol("lean_vectors", file = "verification/rust/crates/verification/src/tests.rs"),
        impl.symbol("visibility_laws", file = "verification/rust/crates/verification/src/lib.rs")
    ]
}

ael.Decision("separate_snapshot_and_overlay") {
    title = "Separate snapshot and overlay"
    statement = "The model distinguishes an untouched child key from an explicitly deleted child key."
    rationale = "A missing override falls through to the fork snapshot. Reclaiming a tombstone while the inherited value remains visible resurrects deleted data."
    motivated_by = [ref.invariant("delete_hides_base")]
    governs = [ref.component("visibility")]
}

ael.Flow("blood_reference") {
    title = "Exercise the Blood package on the shared visibility contract"
    statement = "Require native and VM execution of the same Blood source, exact agreement with the Lean vectors and a seeded sequence property before adding server code."
    mode = "pipeline"
    steps = [
        "Start from the pinned Blood compiler and a clean Linux checkout without Cargo. Check, compile and run the root zerolith package. Compare its entire ordered output to the twelve frozen visibility cases.",
        "Generate parent and child changes, forks and deletions. Compare after every step to an eager copy. Exercise VM shrinking, native runtime guards and sanitizers. Fail empty runs or refused tests.",
        "The executable at this milestone is a reference probe. Keep the product server acceptance open until the actual SQL, branching and recovery workflows pass."
    ]
    satisfies = [ref.requirement("fork_visibility")]
    preserves = [ref.invariant("snapshot_isolation"), ref.invariant("delete_hides_base")]
}

impl.Bind(ref.flow("blood_reference")) {
    verified_by = [
        impl.file("workspace.blood", purpose = "Pin the compiler and include the root package and pkg members."),
        impl.file("package.blood", purpose = "Select the root executable and its test dependencies."),
        impl.file("main.blood", purpose = "Emit the ordered visibility cases from the release executable."),
        impl.file("visibility.blood", purpose = "Resolve one key in the Blood reference."),
        impl.file("visibility_tests.blood", purpose = "Compare generated histories with independent copies and exercise byte boundaries."),
        impl.file("pkg/types/package.blood", purpose = "Keep identity types independent of host capabilities."),
        impl.file("pkg/types/identity.blood", purpose = "Distinguish database, branch and database-local version."),
        impl.file("pkg/types/identity_tests.blood", purpose = "Check all coordinates of the current pre-migration snapshot identity."),
        impl.file("nix/blood.nix", purpose = "Pin the compiler distribution."),
        impl.file("flake.nix", purpose = "Build and run the Blood package in isolation."),
        impl.file("tools/verify", purpose = "Check nonempty VM and native reports and exact Lean output.")
    ]
}
