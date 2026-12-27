//! Single-key visibility fixture for cross-checking the verification toolchain.

#[cfg_attr(verus_keep_ghost, vstd::prelude::verus_verify)]
#[derive(Clone, Copy, Debug)]
pub enum Overlay {
    Inherit,
    Put(u8),
    Delete,
}

/// Resolve a child read against the parent's value at fork time.
#[cfg_attr(
    verus_keep_ghost,
    vstd::prelude::verus_spec(result =>
        ensures
            #![verifier::proof_note("fork_visibility")]
            match overlay {
                Overlay::Inherit => result == base,
                Overlay::Put(value) => result == Some(value),
                Overlay::Delete => result == None,
            }
    )
)]
pub fn visible(base: Option<u8>, overlay: Overlay) -> Option<u8> {
    match overlay {
        Overlay::Inherit => base,
        Overlay::Put(value) => Some(value),
        Overlay::Delete => None,
    }
}

#[cfg(kani)]
#[kani::proof]
fn visibility_laws() {
    let base: Option<u8> = kani::any();
    let value: u8 = kani::any();
    assert_eq!(visible(base, Overlay::Inherit), base);
    assert_eq!(visible(base, Overlay::Put(value)), Some(value));
    assert_eq!(visible(base, Overlay::Delete), None);
}

#[cfg(test)]
mod tests;
