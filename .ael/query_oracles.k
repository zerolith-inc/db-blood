import ael
import ael.ref
import ael.impl

ael.Flow("query_oracles") {
    title = "Check rewrite laws and serial witnesses on PostgreSQL"
    statement = "Challenge the query optimizer and isolation guarantees with independent relational results and a bounded search over serial orders."
    mode = "pipeline"
    steps = [
        "Enumerate small bags containing duplicates and NULL. Compute expected ordered rows independently. Compare equivalent correlated EXISTS and deduplicated join forms, anti-join and NOT EXISTS, and aggregate FILTER and conditional count. Include empty inputs.",
        "Prove the checker can reject an unsafe NOT IN substitution with a NULL inner key and a join that multiplies duplicate matches. Compare multiplicity and type as well as values.",
        "Collect fixed concurrent histories from independent sessions. Record predicate results, writes and final rows. For all committed transactions enumerate serial orders and replay reads, including missing keys. Reject every history without a witness at SERIALIZABLE.",
        "Check scalar evaluation separately, then exercise seeded total predicates over duplicates and NULL through partition, pivot, projected count, update and delete, constant substitution and actual scan plans. Prove partition and count on finite bags. Shrink and replay distinguishing failures.",
        "Use TLC to enumerate one-key savepoint traces under four isolation names. Reconstruct each visible row independently, observe the blocking edge before releasing A and compare every projected response, error and final state against both models. Compare full protocol observations between endpoints.",
        "Require a real counterexample at REPEATABLE READ on the same workload. Include a positive serial execution with multiple successful transactions. Abort effects must be absent, and a serialization failure may occur on a statement or COMMIT. Do not accept an arbitrary rollback as success."
    ]
    satisfies = [ref.requirement("pg_semantics"), ref.requirement("serializable")]
    preserves = [ref.invariant("sql_observations"), ref.invariant("serial_execution")]
}

impl.Bind(ref.flow("query_oracles")) {
    verified_by = [
        impl.file("formal/Rewrite.lean", purpose = "Prove three-way partition and projected count for total deterministic predicates."),
        impl.file("formal/postgres/expressions_probe.py", purpose = "Compare typed scalar responses and shrink generated relational counterexamples."),
        impl.file("formal/vectors/rewrite_regressions.jsonl", purpose = "Replay the minimized row omission before generating predicates."),
        impl.file("formal/TxProbe.tla", purpose = "Generate the legal bounded schedules and expected returns under each isolation level."),
        impl.file("formal/postgres/tx_probe.py", purpose = "Validate complete responses and independent per-statement views, including observed blocking."),
        impl.file("formal/postgres/query_oracles.py", purpose = "Compare bag semantics and serial replay with PostgreSQL on the fixed reference workloads.")]
}
