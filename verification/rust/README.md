# Independent reference tests

The product lives in the root Blood package. This workspace independently checks Rust reference functions and a single-log model against the same Lean test vectors. The results apply only to this workspace.

Enter the dedicated environment from the repository root. Rustup and Kani fetch their toolchains on first use.

```sh
nix develop .#rust-reference
cd verification/rust
tools/verify setup
tools/verify quick
tools/verify proofs
ZEROLITH_SEED=42 tools/verify simulation
tools/verify fuzz
tools/verify mutations
```

- `quick` runs Clippy, formatting checks, the 12 Lean cases, proptest, Loom and commit tests. By default the commit tests simulate failures and lost replies across 64 seeds and use Porcupine to check single-key linearizability.
- `proofs` uses Verus for visibility postconditions, Kani for every combination of byte values, and Miri for loading and comparing test vectors.
- `fuzz` runs 10,000 inputs with operations on four branches under libFuzzer and AddressSanitizer. Replay a failing input with `cargo +nightly-2026-12-20 fuzz run visibility <artifact-path>`.
- `mutations` changes function return values in a temporary copy and checks that the tests detect each fault. See `mutants.out/` for results.

The dedicated CI job runs `tools/verify all` after setup.
