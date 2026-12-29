# Rust reference tests and SQLx comparison

The product lives in the root Blood package. This workspace independently checks Rust reference functions and a single-log model against the same Lean test vectors. The model results apply only to this workspace. The separate SQLx client checks the Blood release executable.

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

The dedicated CI job runs `tools/verify all` after setup, including the SQLx comparison.

## SQLx pool on main

Run only the client comparison from the repository root with
`nix develop .#rust-reference -c verification/rust/tools/verify sqlx`. This runs
rustfmt and Clippy, builds the locked [SQLx 0.9.1 client](sqlx/src/main.rs)
and the release server, then runs [the comparison](sqlx/compare.py).
The default Blood shell and test suite do not use Cargo.

Both disposable servers start with an empty `main` database. They share a
generated SCRAM verifier, user `postgres`, IPv4 loopback and disabled TLS.
Only the port varies for SQLx. PostgreSQL 18.7 uses a private Unix socket
for setup. Blood reads the verifier at startup. The client uses the driver's
default startup parameters and statement cache.

The one-slot pool commits three prepared writes, reads a fourth pending
row, observes `23505` and `25P02` and rolls back. Each physical connection
emits an `after_connect` event. A replacement on the next checkout or a
missing connection event after explicit close fails the check. Both reads
must return the same three ordered binary rows, distinguishing NULL,
empty bytes and `00ff`. The transaction flag records SQLx's local state.
Nine mutations exercise the transcript comparison before the Blood run.
For a fresh fork on an empty parent, call
`compare(client, reference_port, target_port, database)` with the new
branch receipt's `target.dbname`. The comparison repeats the same SQLx
workload and checks that `main` has no `sqlx_pool` table. Running this
step requires the branch routing stack and remains pending here.
