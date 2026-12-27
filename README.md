# Zerolith DB

This repository bootstraps verification for a branchable PostgreSQL-compatible database.
The only Rust code is a one-key visibility fixture. There is no server, persistent
storage, network protocol or durability guarantee yet.

## Start here

Use an unprivileged account on x86-64 Linux with Git and Nix (flakes and nix-command enabled).
The first setup needs network access. The flake provides AEL, Lean, TLC, PostgreSQL,
Rustup, cargo-mutants and lint tools. Rustup installs the toolchains under your account.
Kani downloads its own compiler and CBMC bundle on first use.

```sh
nix develop
tools/verify setup
tools/verify all
```

For subsequent runs use `nix develop -c tools/verify all`. The GitHub Actions workflow
uses the same commands on a Nix-enabled self-hosted runner for trusted branches.
The checks can also run independently.

| Command | Evidence |
| --- | --- |
| `tools/verify quick` | AEL bindings and pins, shell and workflow lint, Rust formatting and Clippy, Lean proofs and generated cases, TLC, Rust tests, PostgreSQL |
| `tools/verify proofs` | Kani checks the Rust function for all optional byte values. Miri runs the vector test and its parser. |
| `tools/verify mutations` | cargo-mutants replaces the return value of `visible` in temporary copies and runs the tests. See `mutants.out/` for results. |

## One contract across tools

The [AEL specification](.ael/visibility.k) distinguishes an inherited value, a local
write and an explicit deletion. A child reads the captured value even after its
parent changes. A deletion masks the captured value.

1. [Lean](formal/Visibility.lean) proves deletion and override properties and emits
   a [TSV fixture](formal/vectors/visibility.tsv) with an absent base and both byte
   boundaries. The four columns are base, operation, argument and expected value.
   After an intentional spec change regenerate with
   `lean -DwarningAsError=true --run formal/Visibility.lean > formal/vectors/visibility.tsv`.
2. [TLC](formal/Visibility.tla) explores a finite fork, parent write and child write
   model. It checks the abstract transitions independently of Rust.
3. [Rust](crates/verification/src/tests.rs) replays the cases. proptest compares
   random operation sequences with an eager copy. Loom explores a small concurrent
   publication example. Keep minimized regressions under version control.
4. [PostgreSQL](tools/postgres) replays the same cases as INSERT, UPSERT and DELETE
   in a temporary cluster on a private Unix socket. This exercises the reference
   server and checks row outcomes. PostgreSQL compatibility tests need a second
   server once the database exists.

AEL checks references and detects changed pins. It does not execute proofs.
Review changes to specifications and verifier pins together with the corresponding
evidence. The workflow validates the checked-out revision. Protecting changes to
the specification against a different Git revision requires repository review rules.
