"""Port of engine/src/hash.rs's #[cfg(test)] module."""

from tidepool_engine.hashing import sha256_hex, url_domain


def test_same_input_hashes_the_same():
    assert sha256_hex("https://example.com") == sha256_hex("https://example.com")
    assert sha256_hex("https://example.com") != sha256_hex("https://example.org")


def test_extracts_domain():
    assert url_domain("https://mail.google.com/mail/u/0/#inbox") == "mail.google.com"
    assert url_domain("not a url") is None
