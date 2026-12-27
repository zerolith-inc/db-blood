import ael
import ael.ref

ael.Operation(ref.component("postgres"), "value_boundaries") {
    title = "Preserve contextual scalar behavior"
    statement = "Keep collation provenance, typmods, special values and calendar components until the operation consuming them."
    post = [
        "Reject conflicting explicit collations even for concatenation (42P21). Implicit C and POSIX operands can concatenate, yet comparison fails with 42P22 and sorting the concatenation with 42P21. An explicit override resolves the comparison.",
        "A local calendar day and 24 hours compare equal as intervals. Adding them to midnight on the spring and fall transitions in America/New_York can yield different local times. Respect a change of session zone for subsequent statements.",
        "Accept TIME 24:00:00 and distinguish it from midnight. Zero-duration addition wraps it to midnight. Reject the next microsecond with 22008. Round to the requested precision and carry into the next day for timestamps.",
        "Preserve positive infinity under finite forward addition. Reject positive infinity minus itself for timestamps and intervals with 22008. Sort numeric NaN above infinity and equal to itself.",
        "On the reference platform numeric half ties round away from zero while float8 rounds 2.5 to 2. Distinguish padded character byte length from trimmed text length and accept excess spaces on character varying assignment."
    ]
    preserves = [ref.invariant("sql_observations")]
}

ael.Operation(ref.component("postgres"), "containers") {
    title = "Array and JSONB operations"
    statement = "Resolve the operand type and distinguish SQL NULL, JSON null, a missing key, an empty array and an array containing NULL."
    post = [
        "Concatenation with a null array preserves the other array. A typed null element appends a slot. Distinguish incompatible dimensions (2202E) from appending a scalar to a multidimensional array (22000). Array equality matches null elements, containment and overlap do not. Containment ignores duplicate multiplicity.",
        "An incomplete scalar subscript read returns a typed NULL, a slice preserves dimensions, reversed bounds yield an empty array and an explicit null bound yields NULL. One-dimensional assignment can extend either end with null gaps. Reject the wrong subscript count on write (2202E).",
        "JSONB containment disregards array order and duplicates and can reuse an object to match multiple contained objects. An array can contain a top-level primitive. Do not apply that shortcut inside object values. SQL arrays of JSONB compare elements for equality.",
        "JSONB string existence searches only the top level. Ignore NULL search terms for ?| and ?&, using false and true respectively for no terms. Concatenation merges objects shallowly, promotes scalars to arrays and propagates SQL NULL.",
        "Subscript writes can create intermediate objects, store JSON null from SQL NULL and pad distant positive indexes. Reject crossing a scalar or extending too far below zero (22023). jsonb_set instead leaves a scalar crossing unchanged, prepends or appends at distant final indexes, and propagates SQL NULL. jsonb_set_lax defaults to storing JSON null."
    ]
    preserves = [ref.invariant("sql_observations")]
}

ael.Operation(ref.component("postgres"), "query_levels") {
    title = "Preserve query-level scope and cardinality"
    statement = "Keep binding, evaluation demand, row multiplicity and null extension through flattening, aggregation and window execution."
    post = [
        "Check recursive outputs against the type fixed by the nonrecursive term. Reject smallint becoming integer (42804) even when ordinary UNION ALL would promote it. An unused MATERIALIZED read can skip evaluation. Execute an unused modifying CTE to completion.",
        "An aggregate referencing only the parent level in its arguments and filter belongs to that level. Enforce grouping there (42803) and scalar cardinality separately (21000). A RIGHT JOIN LATERAL reference to the left is invalid (42P10).",
        "Null-extend projected expressions, including constants and COALESCE, on the missing side of an outer join. FULL JOIN USING exposes the merged key and both separately qualified keys.",
        "With empty input emit one count of zero per empty grouping set and no groups for an ordinary key. Allow a bare output alias in GROUP BY. Resolve input columns first in a conflict. Do not substitute aliases inside expressions.",
        "Offset RANGE isolates NULL peers while GROUPS can include an adjacent non-null group. Reject multiple sort keys for offset RANGE or no ordering for GROUPS with 42P20. Reject a negative ROWS offset with 22013."
    ]
    preserves = [ref.invariant("sql_observations")]
}

ael.Operation(ref.component("postgres"), "migration_constraints") {
    title = "Validate migrations and referential actions"
    statement = "Observe the failing statement, diagnostic objects, transaction state, remaining rows, sequence positions and catalog after each migration."
    post = [
        "Deferred NO ACTION allows deleting parent then child before commit. ON DELETE or ON UPDATE RESTRICT rejects removal or replacement of a referenced integer key immediately with 23001 even when the constraint is initially deferred.",
        "Allow SET NULL on a non-nullable child column at definition time. On a matching delete enforce 23502 and undo the parent deletion. SET DEFAULT evaluates the current default. A non-null key without a parent fails with 23503. MATCH SIMPLE exempts keys containing NULL. MATCH FULL exempts all-null keys but rejects partial nulls with 23503, including those produced by an action.",
        "A partial unique index alone cannot back a foreign key (42830). A deferrable unique constraint cannot back it even when initially immediate (55000). An empty referencing table still prevents standalone parent TRUNCATE (0A000).",
        "For GENERATED ALWAYS identity reject manual INSERT and UPDATE (428C9) except authorized insert override or DEFAULT. OVERRIDING SYSTEM VALUE stores the supplied value without advancing the generator. OVERRIDING USER VALUE ignores the supplied value and generates one. A failed duplicate automatic insert consumes its value. UPDATE to DEFAULT obtains a new value.",
        "Record NOT NULL NOT VALID with contype n and convalidated false. Enforce new rows with 23502. Validate existing rows only after repair. Reject dropping NOT NULL from primary and identity columns with 42P16 and 42601 respectively.",
        "Reject a type change under a dependent view or generated expression (0A000). After removing the view, check foreign key comparison compatibility (integer to text fails with 42804, integer to bigint succeeds). Failed changes preserve existing metadata."
    ]
    preserves = [ref.invariant("sql_observations")]
}

ael.Operation(ref.component("postgres"), "catalog_context") {
    title = "Observe transactional metadata and execution privileges"
    statement = "Reflect actual branch-local catalog and effective role at statement execution, including cached statement reuse."
    post = [
        "Keep column ordinals across drops. Filter dropped attributes from user columns. Expose identity, generated expressions, defaults, typmods, index predicates, ordered foreign key pairs and validation flags through joined catalog views. Roll back column renames and additions with their metadata.",
        "Use the current role on EXECUTE. Deny all rows with no applicable permissive policy. Combine permissive policies by OR and restrictions by AND. Distinguish filtered old rows from a rejected proposed row (42501). Ordinary owners bypass policies until FORCE. Test with an owner without superuser or BYPASSRLS.",
        "Role membership, inherited object privileges and permission to SET ROLE are distinct. Under INHERIT FALSE and SET TRUE, selecting as the member can fail with 42501. After switching roles an unqualified name can still fail with 42P01 until the new role has schema USAGE. Restore the original identity on RESET ROLE.",
        "Use WITH CHECK for the proposed row even when USING admitted its old version. A SELECT-only policy can expose rows that UPDATE cannot target. Restore policies and the role after rolling back DISABLE ROW LEVEL SECURITY and SET LOCAL ROLE.",
        "A unique conflict with a filtered row can suppress an insert under DO NOTHING. The corresponding DO UPDATE must enforce policy. Recheck SELECT permission after revoke, including information_schema visibility. Reset the role before checking stored rows."
    ]
    preserves = [ref.invariant("sql_observations"), ref.invariant("predicate_truth")]
}

ael.Operation(ref.component("postgres"), "access_paths") {
    title = "Check equivalent access paths"
    statement = "For a total ordering and fixed snapshot, compare full results and column metadata under actual sequential and index scans."
    post = [
        "Require physical plan evidence for the tested relation and named index on the reference. A disabled planner option alone does not establish which path ran. Plan shape itself is outside client compatibility.",
        "Cover duplicate and null keys, a partial index predicate, an expression key, local update, deletion and reinsertion, rollback to savepoint, and an external committed update before and after snapshot renewal.",
        "Compare both paths with independently specified rows. A shared wrong answer fails. Repeat on the candidate across storage transitions in the index equivalence contract."
    ]
    preserves = [ref.invariant("index_equivalence"), ref.invariant("sql_observations")]
}
