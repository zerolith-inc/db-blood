use super::{Overlay, visible};
use proptest::prelude::*;

#[test]
fn lean_vectors() {
    fn value(field: &str) -> Option<u8> {
        (field != "none").then(|| field.parse().expect("expected a byte or none"))
    }

    let vectors = include_str!("../../../../../formal/vectors/visibility.tsv");
    assert_eq!(vectors.lines().count(), 12);
    for row in vectors.lines() {
        let [base, op, argument, expected] = row.split('\t').collect::<Vec<_>>()[..] else {
            panic!("invalid vector: {row}");
        };
        let overlay = match (op, value(argument)) {
            ("inherit", None) => Overlay::Inherit,
            ("put", Some(v)) => Overlay::Put(v),
            ("delete", None) => Overlay::Delete,
            _ => panic!("invalid overlay: {row}"),
        };
        assert_eq!(visible(value(base), overlay), value(expected), "{row}");
    }
}

#[derive(Clone, Debug)]
enum Action {
    WriteParent(Option<u8>),
    Fork,
    WriteChild(Option<u8>),
}

fn actions() -> impl Strategy<Value = Action> {
    prop_oneof![
        any::<Option<u8>>().prop_map(Action::WriteParent),
        Just(Action::Fork),
        any::<Option<u8>>().prop_map(Action::WriteChild),
    ]
}

proptest! {
    #[test]
    fn operation_sequences(
        initial in any::<Option<u8>>(),
        steps in prop::collection::vec(actions(), 1..64),
    ) {
        let mut parent = initial;
        let (mut base, mut overlay) = (parent, Overlay::Inherit);
        // The reference child eagerly copies the parent and applies writes directly.
        let mut expected = parent;
        for action in steps {
            match action {
                Action::WriteParent(value) => parent = value,
                Action::Fork => {
                    base = parent;
                    overlay = Overlay::Inherit;
                    expected = parent;
                }
                Action::WriteChild(value) => {
                    overlay = value.map_or(Overlay::Delete, Overlay::Put);
                    expected = value;
                }
            }
            prop_assert_eq!(visible(base, overlay), expected);
        }
    }
}

#[test]
fn fork_during_publication() {
    use loom::sync::Arc;
    use loom::sync::atomic::{AtomicBool, AtomicU8, Ordering};

    loom::model(|| {
        let parent = Arc::new((AtomicU8::new(0), AtomicBool::new(false)));
        let writer = Arc::clone(&parent);
        let publication = loom::thread::spawn(move || {
            writer.0.store(42, Ordering::Relaxed);
            writer.1.store(true, Ordering::Release);
        });

        let published = parent.1.load(Ordering::Acquire);
        let base = published.then(|| parent.0.load(Ordering::Relaxed));
        publication.join().unwrap();
        assert_eq!(visible(base, Overlay::Inherit), published.then_some(42));
    });
}
