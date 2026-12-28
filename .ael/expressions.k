import ael
import ael.ref
import ael.impl

ael.Requirement("typed_evaluation") {
    title = "Context-sensitive expression evaluation"
    statement = "Preserve PostgreSQL 18 type selection, nullability, values and errors across operators, common type contexts, casts and assignment."
    description = "Compare the same ordered inputs across contexts. Passing an explicit cast does not imply that assignment, implicit conversion, or mixed-type operators must succeed."
}

ael.Invariant("predicate_truth") {
    title = "Three-valued predicate semantics"
    statement = "True, false and unknown remain distinguishable through Boolean composition and collapse only at the consuming SQL construct."
    scope = [ref.component("postgres")]
    description = "WHERE, ON, HAVING, FILTER, CASE WHEN and row-policy predicates require true. A CHECK fails only for false. A null element is distinct from an empty input and from a null array."
}

ael.Operation(ref.component("postgres"), "operator_resolution") {
    title = "Resolve binary operators"
    statement = "Bind overloaded operators using visible candidates, operand types and implicit casts before computing the value."
    post = [
        "Preserve the two operand positions. Prefer an exact match. For one unknown literal and a known type, consider that known type for both arguments when seeking an exact binary operator.",
        "After exact matching, follow domain-base, implicit conversion, preferred-type and unknown-category rules. A typed NULL contributes its declared type. A NULL result cannot hide a missing operator.",
        "Distinguish integral division and remainder from numeric and floating arithmetic. Preserve sign, precision, overflow and division by zero. Distinguish date minus date, date minus interval and timestamp subtraction.",
        "Preserve NULL propagation for strict operators. Compare arrays by element semantics and dimensional information, and JSONB by its typed comparison rather than source spelling."
    ]
    errors = {
        unresolved = "Use 42883 for no compatible operator and 42725 for unresolved ambiguity. A chosen operator can still fail during input conversion."
        invalid_value = "Match the conversion or evaluation SQLSTATE and one-based error position where PostgreSQL supplies one."
    }
    satisfies = [ref.requirement("typed_evaluation")]
    preserves = [ref.invariant("sql_observations")]
}

ael.Operation(ref.component("postgres"), "common_type") {
    title = "Find a shared type"
    statement = "Resolve each output position independently before evaluating CASE, COALESCE, VALUES, ARRAY and set operations."
    post = [
        "Keep identical non-unknown input types, including a shared domain. Otherwise treat domains as their base types. All-unknown inputs become text. Ignore unknowns during candidate selection and convert them to the final type.",
        "Reject incompatible categories. Consider remaining inputs left to right, changing the candidate when only the forward implicit conversion exists and stopping on a preferred type. Verify every conversion to the selected candidate.",
        "For CASE consider ELSE before THEN arms in type resolution. For nested UNION resolve each pair at its nesting level. VALUES considers all rows together. A non-selected arm still contributes to type resolution.",
        "Preserve typmods where the construct retains them, including equal and unequal length or scale declarations. Compare declared metadata separately from whether a value is null."
    ]
    errors = { incompatible = "Preserve 42804 for incompatible common types and distinguish an invalid literal of an otherwise resolvable type." }
    preserves = [ref.invariant("sql_observations")]
}

ael.Operation(ref.component("postgres"), "coercion") {
    title = "Coerce typed values"
    statement = "Distinguish assignment, explicit casts, typed parameters and untyped input before enforcing destination modifiers and constraints."
    post = [
        "Probe explicit conversion and insertion into a typed column separately. Compare the returned destination value, type and modifier. Read back stored values and metadata independently of INSERT RETURNING. A failed assignment leaves the destination unchanged.",
        "An unknown string literal may be parsed as the target type. Text parameters need a valid conversion. Preserve first-use parameter inference and the distinction between indeterminate and inconsistent parameter use.",
        "Check character length in characters, trailing blank treatment, fixed-length padding and excess nonblank input. For NUMERIC round to scale before checking precision. Preserve negative scale, carry across a boundary and zero.",
        "An implicit conversion in an expression does not authorize a lossy assignment in a different context. Observe each conversion on the same pinned PostgreSQL release."
    ]
    errors = { parameter = "Distinguish 42P18 for an unresolved parameter from 42P08 for inconsistent parameter deduction. A rejected PREPARE reserves no usable statement." }
    preserves = [ref.invariant("sql_observations")]
}

ael.Operation(ref.component("postgres"), "predicate") {
    title = "Consume Boolean expressions"
    statement = "Apply the consumer's truth rule after composition, including negation, joins, constraints and aggregate filters."
    post = [
        "FALSE dominates AND, TRUE dominates OR and NOT preserves unknown. IS TRUE, IS FALSE and IS UNKNOWN produce non-null Boolean results.",
        "ANY on an empty array is false and ALL is true even with a null comparison input. A null array yields unknown for either. Otherwise preserve unknown unless a decisive element exists.",
        "IN and NOT IN over a subquery preserve nulls and the empty case. Do not replace NOT IN with NOT EXISTS when their truth results differ.",
        "A null-extended row from an outer join is formed after ON filtering and before WHERE. Preserve multiplicity on both sides. CHECK admits unknown while WHERE rejects it."
    ]
    preserves = [ref.invariant("predicate_truth"), ref.invariant("sql_observations")]
}

ael.Flow("expression_cases") {
    title = "Typed expression acceptance"
    statement = "Check the frozen cross-product of ordered operands and contexts plus independent three-valued logic and SQL consumer checks."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("postgres").operation("coercion")) { action = "Compare an explicit truncating varchar cast with assignment of an overlong value. Require assignment error 22001." },
        ael.Step(ref.component("postgres").operation("common_type")) { action = "Compare left-associated UNION of two NULLs then an integer with a single VALUES list. Require 42804 only for the former." },
        ael.Step(ref.component("postgres").operation("containers")) { action = "Compare a NULL array with a NULL element under concatenation. Require unchanged versus extended array." },
        ael.Step(ref.component("postgres").operation("expressions")) { action = "Evaluate NULL NOT IN a nonempty set and compare with NOT EXISTS. Distinguish unknown from true." },
        ael.Step(ref.component("postgres").operation("operator_resolution")) { action = "Compare integer and numeric operands in both orders. Require the pinned operator result and type OID." },
        ael.Step(ref.component("postgres").operation("predicate")) { action = "Pass an unknown predicate to WHERE and CHECK. Require row filtering and successful constraint validation respectively." },
        ael.Step(ref.component("postgres").operation("value_boundaries")) { action = "Add a calendar day and 24 hours across New York spring DST. Require different instants one hour apart." },
        "Evaluate each typed and unknown sample in each allowed position of the resolution matrix. Include failed resolutions. Refuse missing, extra or duplicated matrix coordinates.",
        "Compare successful field OID, type modifier, text value or SQL NULL, command tag, result cardinality and idle state. For failures compare SQLSTATE and position. Preserve the exact failing expression in diagnostics.",
        "Exercise the full three-value algebra against Lean-generated vectors. Require a single row with Boolean fields in each truth and membership probe. Independently compare membership with the same values in arrays and a subquery, including empty and null inputs.",
        "Repeat on a fresh candidate schema. Check that failures never leave rows or an aborted session behind after an implicit command."
    ]
    satisfies = [ref.requirement("typed_evaluation"), ref.requirement("pg_semantics")]
    preserves = [ref.invariant("predicate_truth"), ref.invariant("sql_observations")]
}

impl.Bind(ref.invariant("predicate_truth")) {
    verified_by = [
        impl.file("formal/Predicates.lean", purpose = "Prove the pure Boolean laws including negated ANY over arbitrary finite lists."),
        impl.file("formal/vectors/predicates.tsv", purpose = "Keep all nine Lean truth pairs reproducible."),
        impl.file("formal/postgres/predicates.py", purpose = "Check SQL truth consumers and finite membership cases against the Lean algebra on PostgreSQL.")
    ]
    unverified = [impl.Gap { reason = "Check Blood evaluation, optimizer rewrites and error behavior separately. The pure proofs assume already evaluated operands." }]
}

impl.Bind(ref.flow("expression_cases")) {
    verified_by = [
        impl.file("formal/postgres/resolution.py", purpose = "Check both operand orders, common types, explicit casts and actual column assignments."),
        impl.file("pkg/executor/integer_tests.blood", purpose = "Distinguish PostgreSQL bigint syntax errors, signed limits and overflow ordering during literal conversion."),
        impl.file("formal/postgres/resolution.jsonl", purpose = "Freeze each PostgreSQL result or SQLSTATE and error position by ordered matrix coordinate.")
    ]
}
