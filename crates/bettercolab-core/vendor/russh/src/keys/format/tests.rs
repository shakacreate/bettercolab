#[cfg(any(feature = "key-ecdsa", feature = "key-encryption"))]
use ssh_key::Algorithm;
#[cfg(feature = "key-encryption")]
use ssh_key::PrivateKey;

#[cfg(feature = "key-encryption")]
use crate::keys::pkcs8::{decode_pkcs8, encode_pkcs8_encrypted};

#[cfg(feature = "key-ecdsa")]
use super::decode_secret_key;

#[cfg(feature = "key-ecdsa")]
#[test]
fn test_ec_private_key() {
    let key = r#"[public test fixture omitted]"#;
    decode_secret_key(key, None).unwrap();
}

#[cfg(feature = "key-encryption")]
#[test]
fn test_pkcs8_roundtrip() {
    let password = b"SomePassword";
    let original_key = PrivateKey::random(&mut rand::rng(), Algorithm::Ed25519).unwrap();

    let encrypted = encode_pkcs8_encrypted(password, 10, &original_key).unwrap();
    let decrypted = decode_pkcs8(&encrypted, Some(password)).unwrap();
    assert_eq!(decrypted, original_key);
}

#[cfg(feature = "key-ecdsa")]
#[test]
fn test_ec_private_key_with_full_domain_params() {
    // This key uses full EC domain parameters instead of a named curve OID.
    // Generated with: openssl ecparam -name prime256v1 -genkey -param_enc explicit -noout
    // The sec1 crate cannot parse this format; our fallback parser handles it.
    let key = "[public test fixture omitted]";
    let result = decode_secret_key(key, None);
    assert!(result.is_ok(), "Failed to parse EC key with full domain params: {:?}", result.err());
    let pk = result.unwrap();
    assert_eq!(pk.algorithm(), Algorithm::Ecdsa {
        curve: ssh_key::EcdsaCurve::NistP256,
    });
}

#[cfg(feature = "key-ecdsa")]
#[test]
fn test_ec_p521_private_key_with_full_domain_params() {
    // P-521 key with full EC domain parameters (not named curve OID).
    // Generated with: openssl ecparam -name secp521r1 -genkey -param_enc explicit -noout
    let key = "[public test fixture omitted]";
    let result = decode_secret_key(key, None);
    assert!(result.is_ok(), "Failed to parse P-521 key with full domain params: {:?}", result.err());
    let pk = result.unwrap();
    assert_eq!(pk.algorithm(), Algorithm::Ecdsa {
        curve: ssh_key::EcdsaCurve::NistP521,
    });
}

#[cfg(feature = "key-ecdsa")]
#[test]
fn test_ec_malformed_der_returns_error() {
    // Completely invalid data — not valid SEC1 or PKCS#8
    let result = decode_secret_key("[public test fixture omitted]", None);
    assert!(result.is_err(), "Should fail on malformed DER");

    // Truncated SEC1 key
    let result = decode_secret_key("[public test fixture omitted]", None);
    assert!(result.is_err(), "Should fail on truncated key");
}
