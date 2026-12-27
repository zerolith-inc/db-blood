#![no_main]

use libfuzzer_sys::fuzz_target;
use zerolith_verification::{Overlay, visible};

fuzz_target!(|data: &[u8]| {
    const BRANCHES: usize = 4;
    let mut branches = [(None, Overlay::Inherit); BRANCHES];
    // The oracle copies values eagerly. It has no overlay or call to visible.
    let mut expected = [None; BRANCHES];

    for &[op, arg] in data.as_chunks::<2>().0 {
        let dst = usize::from(op / 3) % BRANCHES;
        match op % 3 {
            0 => {
                // Fork any branch, including one that is itself a child.
                let src = usize::from(arg) % BRANCHES;
                let (base, overlay) = branches[src];
                branches[dst] = (visible(base, overlay), Overlay::Inherit);
                expected[dst] = expected[src];
            }
            1 => {
                branches[dst].1 = Overlay::Put(arg);
                expected[dst] = Some(arg);
            }
            _ => {
                branches[dst].1 = Overlay::Delete;
                expected[dst] = None;
            }
        }
        // Reading every branch catches changes to untouched descendants.
        for ((base, overlay), value) in branches.into_iter().zip(expected) {
            assert_eq!(visible(base, overlay), value);
        }
    }
});
