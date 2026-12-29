# Zerolith DB

A self-hosted relational database written in [Blood](https://github.com/anomalyco/blood).
Fork a database at a commit, change rows and columns on the new branch, and keep
working on the original. The branches share their history and store their own changes.

The local server supports a subset of PostgreSQL 18 SQL and wire protocol features.
Use disposable data while storage formats are subject to change.

[Documentation](docs/README.md) · [Roadmap](docs/milestones.md) · [Contributing](CONTRIBUTING.md) · [Fair Source license](LICENSE.md)

## Install

Prebuilt Linux binaries, Nix packages and multi-architecture OCI container images
are available for Linux (`x86_64`, `arm64`). Apple Silicon macOS (`arm64`) can
build the Nix package or run the Linux container image; native macOS local storage
is pending removal of Linux `/proc/self/fd` path pinning.

- **Nix**: `nix build github:zerolith-inc/db --no-link` or `nix run github:zerolith-inc/db`
- **Container (GHCR)**: `docker pull ghcr.io/zerolith-inc/db:edge` (tagged releases also publish `:<version>` and `:latest` for `linux/amd64` and `linux/arm64`; note that the current M6 local server listens on IPv4 loopback only, so use `--network host` on Linux or connect from inside the container)
- **GitHub Releases**: download `zerolith-<version>-<target>.tar.gz` and `SHA256SUMS.txt` from [Releases](https://github.com/zerolith-inc/db/releases)

See [Development and distribution](docs/development.md#start-a-persistent-local-server) for credentials and startup flags.

## Try a branch

On Linux (`x86_64`, `arm64`), install Git and Nix with `flakes` and `nix-command`
enabled. Clone this repository and run one command from its root as a regular user.
Nix fetches the pinned compiler and development tools on the first run.

```sh
nix develop -c python3 -I examples/branches.py
```

The [demo](examples/branches.py) writes two keys to a temporary local store, forks
`trial` from `main`, then runs each operation in a fresh process. Each column shows
the values of keys 1 and 2 read from the Blood engine.

```text
Operation                 main (1, 2)        trial (1, 2)
Fork trial from main      base, keep         base, keep
Update 1 on main          parent, keep       base, keep
Delete 1, edit 2 on trial parent, keep       (absent), child
Reopen the store          parent, keep       (absent), child
```

The update on `main` leaves `trial` at its original value. Deleting key 1 on
`trial` leaves it intact on `main`. The demo uses the [key-value engine](docs/branch-kv.md)
directly and removes its temporary database on exit.

## Try SQL

Run the [local server check](formal/local_process.py) to start Zerolith DB, connect
with `psql` and libpq, and read committed rows back after a forced restart.
The check creates its own temporary data directory and credentials.

```sh
out=$(nix build --no-link --print-out-paths)
nix develop -c python3 -I formal/local_process.py "$out/bin/zerolith"
```

For your own queries, see [Start a persistent local server](docs/development.md#start-a-persistent-local-server).

### Branch a local database

[Create the local credentials](docs/development.md#start-a-persistent-local-server)
once. In both shells, use the same Unix account and run the following from the
repository root inside `nix develop`.

```sh
out=$(nix build --no-link --print-out-paths)
export PATH="$out/bin:$PATH"
export ZEROLITH_ADMIN_FILE="$HOME/.zerolith-local/operator"
export ZEROLITH_ADMIN_SOCKET="$HOME/.zerolith-local/admin.sock"
export ZEROLITH_STATE_DIR="$HOME/.zerolith-local/requests"
install -d -m 700 "$ZEROLITH_STATE_DIR"
export PGPASSFILE="$HOME/.zerolith-local/pgpass" PGUSER=postgres
export PGHOST=127.0.0.1 PGPORT=5432 PGSSLMODE=disable PGREQUIREAUTH=scram-sha-256
```

[Start the server and compare two branches](docs/phase-1.md#1-give-an-agent-a-work-branch).
Keep the request directory for retries. The local management socket grants
administrator access to the server's Unix account.

## What works today

| Entry point | What you can try |
| --- | --- |
| [Storage engine](docs/branch-kv.md) | Copy-on-write branches, historical reads, snapshots, two-sided diffs and local recovery. |
| [Direct SQL](docs/verification-map.md#m5-branching-and-ddl) | Change rows, columns and indexes on separate branches. Compare query results with PostgreSQL 18. |
| [Local server](docs/development.md#sql-and-protocol-coverage) | Connect on loopback as an administrator or with branch-scoped credentials. Try basic DDL and DML, transactions, savepoints and prepared statements. |
| [Management CLI](docs/phase-1.md#1-give-an-agent-a-work-branch) | Create databases, create and compare branches, issue scoped credentials, inspect history and move a committed SQL view to a new database. |

[Phase 1](docs/phase-1.md) targets PostgreSQL application compatibility, S3-backed
storage and isolated workspaces for agents. Reviewed changes and replicated
deployments are still in development.

## How we check the engine

We compare branch reads with [independent full copies](docs/branch-oracle.md),
[stop processes during writes](docs/recovery-order.md) and replay SQL against a
pinned PostgreSQL server. [Lean and TLA+](docs/development.md#one-contract-across-tools)
cover individual properties and schedules. The [verification map](docs/verification-map.md)
separates model results from tests on the running database.

## License

Zerolith DB is Fair Source under the [Functional Source License 1.1 (FSL-1.1-ALv2)](LICENSE.md).
Two years after we first make each version available, you may also use that
version under the [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0).
