//! Hashing/normalization helpers for target identity. SPEC.md §4.1 requires
//! `url_hash` and `file_path_hash` to be sha256 of the *normalized* value,
//! not the raw string, so the identity is stable but the raw path/URL
//! isn't sitting in the database at rest.

use sha2::{Digest, Sha256};

pub fn sha256_hex(input: &str) -> String {
    let mut hasher = Sha256::new();
    hasher.update(input.as_bytes());
    hasher.finalize().iter().map(|b| format!("{b:02x}")).collect()
}

/// Intentionally minimal for now (whitespace trim only). SPEC.md doesn't
/// pin down real normalization rules (query param ordering, fragment
/// stripping, trailing slashes) -- that's a real design decision that
/// deserves its own pass once there's a concrete need (e.g. two URLs that
/// should collapse to one target), not something to guess at here.
pub fn normalize_url(raw: &str) -> String {
    raw.trim().to_string()
}

pub fn url_domain(raw: &str) -> Option<String> {
    url::Url::parse(raw).ok()?.host_str().map(str::to_string)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn same_input_hashes_the_same() {
        assert_eq!(sha256_hex("https://example.com"), sha256_hex("https://example.com"));
        assert_ne!(sha256_hex("https://example.com"), sha256_hex("https://example.org"));
    }

    #[test]
    fn extracts_domain() {
        assert_eq!(
            url_domain("https://mail.google.com/mail/u/0/#inbox"),
            Some("mail.google.com".to_string())
        );
        assert_eq!(url_domain("not a url"), None);
    }
}
