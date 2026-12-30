import ael
import ael.ref

ael.Decision("next_engine") {
    title = "Design the Rust engine from two sources of requirements"
    statement = "Carry over only application compatibility with upstream PostgreSQL and the user needs served by Zerolith-specific features. For example, users can branch from a consistent state and work independently."
    description = "Use PostgreSQL 18 as the application reference. Retain custom capabilities at the requirements level only. Existing Zerolith interfaces, detailed semantics, architectures, deployment profiles, performance budgets, tests and release gates impose no obligations on Rust."
    rationale = "Applications depend on PostgreSQL behavior. Users need the capabilities of branches and other extensions without depending on how the pre-release engine delivered them."
    governs = [ref.requirement("pg_semantics"), ref.requirement("fork_visibility")]
}
