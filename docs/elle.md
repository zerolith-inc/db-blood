# Checking transaction histories with Elle

Run `nix develop -c tools/elle` to invoke `elle.list-append/check` from
[Elle 0.2.8](https://clojars.org/elle/versions/0.2.8). Nix downloads the
[pinned JARs](../nix/elle.nix) when it first builds the environment.
Subsequent checks run offline without a database server or display.

In the [fixed histories](../formal/elle/check.clj), two clients append unique values
to two initially empty lists, x and y, and read entire lists. Each transaction's
invocation and completion are recorded in Jepsen format.

| History | Elle model | Expected verdict |
| --- | --- | --- |
| T0 reads an empty y and appends 1 to x. Concurrently, T1 reads 1 from x and appends 2 to y. | Serializable | Valid in the order T0 → T1 |
| Same operations, but T1 also reads an empty list from x | Serializable | G2-item due to a cycle of read-write dependencies |
| Same write skew | Snapshot Isolation | Valid because both transactions can read the lists as they were at the start, when both were empty |
| The response to the append to x is lost (`:info`). Another client appends to y, then observes both values. | Read Committed | Consistent with the append to x having committed |
| Same observation, but the append to x aborted (`:fail`) | Read Committed | G1a because a client read an aborted write |

Valid cases require `:valid? true`. Anomalous cases require `:valid? false` and evidence
of the specified anomaly. An inconclusive verdict, a history with no successful transactions,
a count below the required minimum, or an execution error fails the check.
If the verdict differs from the expected result, the check prints the history and Elle's result to stderr.

This check covers the classification of synthetic histories under the
[independent verification contract](../.ael/simulation.k). The existing Porcupine check
covers real-time ordering for a single key. Jepsen fault injection, recovery, and history
collection on real replicas, the mapping to Blood's SQL isolation levels, and tracking
of administrative operations remain unverified.
