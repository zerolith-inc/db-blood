//! Single-key visibility fixture for cross-checking the verification toolchain.

#[derive(Clone, Copy, Debug)]
pub enum Overlay {
    Inherit,
    Put(u8),
    Delete,
}

/// Resolve a child read against the parent's value at fork time.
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
