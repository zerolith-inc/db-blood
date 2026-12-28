import ael
import ael.ref
import ael.impl

ael.Flow("logical_meter_cases") {
    title = "Count logical effects before reserving write capacity"
    statement = "Compare uncompressed logical records to fixed reference bytes before charging an effect. Reserve rows and bytes together. Preserve independently spent work across partial and complete rollback."
    description = "Reference revision 1 covers text keys, small typed tuples and two metadata examples. Field widths, type tags and metadata row counts are fixture conventions. Product encoding, other types, shared runtime accounting and durable recovery require separate evidence."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("control").operation("budget")) { action = "Reserve the last row and request another. Refuse the excess, release on rollback and retain independent sequence costs. Attempt to set a principal's budget in another database without administrative rights there. Deny the call and preserve the prior limits." },
        "For each logical effect fix one operation tag, stable object identity and length-framed key. Include a changed key and one complete typed result on a key move. Distinguish NULL, empty text and multibyte text. Cover repeated equal updates, deletion without a result tuple, catalog change and sequence allocation. Exclude WAL framing, indexes, replicas and compaction.",
        "Match the exact versioned bytes and length of every vector. With sufficient rows, test the byte limit one below, at and one above the cost. Separately exhaust rows. A refusal returns 53400 before the effect and leaves neither dimension partially reserved.",
        "With one row and 100 bytes, reserve the 25-byte insert then refuse the 35-byte key move. With one row and 25 bytes, independently spend 25 bytes on the sequence then refuse the insert. Require 53400 on each second request and preserve both counters in both dimensions. With spent and held charges together test every permutation of the insert, independent allocation and delete at the exact combined byte cost and one byte below it.",
        "Hold a parent mutation across SAVEPOINT. Reserve a key change and independently charge a durable sequence allocation against the same remaining limit. ROLLBACK TO releases the discarded work only. RELEASE transfers later reservations to the parent. Test both outer commit and abort. An independent allocation cannot spend capacity already reserved by the transaction.",
        "Under the same checks require distinct counterexamples for faulty encoding, admission and reservation lifetime."
    ]
    satisfies = [ref.requirement("reviewed_work")]
    preserves = [ref.invariant("bounded_work"), ref.invariant("scope_binding")]
}

impl.Bind(ref.flow("logical_meter_cases")) {
    verified_by = [
        impl.file("formal/logical_meter.py", purpose = "Compare logical record bytes to fixed vectors, exercise row and byte admission, savepoints and independent sequence charges, and detect faulty rules."),
        impl.file("formal/vectors/logical_meter.tsv", purpose = "Freeze the expected rows, byte lengths and exact logical bytes of reference revision 1.")
    ]
}
