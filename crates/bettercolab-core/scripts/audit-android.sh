#!/bin/sh
# CI gate for the Rust core (NOT an APK, linker, emulator or physical device test).
# Prerequisites: Rust and rustup target add aarch64-linux-android.
set -eu
cd "$(dirname "$0")/.."
target=aarch64-linux-android
tmp="$(mktemp -d)"
trap 'rm -f "$tmp/active" "$tmp/deps"; rmdir "$tmp"' EXIT
# Cargo.lock may include dependencies of disabled features and unrelated targets.
# Inspect only the activated build + normal edges, not text matches in Cargo.lock.
cargo tree --locked --target "$target" -e normal,build --prefix none > "$tmp/active"
awk '{print $1}' "$tmp/active" | sort -u > "$tmp/deps"
if grep -E '^(openssl(-sys|-src|-macros|-probe)?|native-tls|hyper-tls|tokio-native-tls|ring|aws-lc-(rs|sys|fips-sys)|cc|cmake|bindgen|pkg-config|libssh2-sys|ssh2|libz-sys|zstd-sys|bzip2-sys|libsqlite3-sys)$' "$tmp/deps"; then
    echo 'Rejected: native provider, native-library build chain or system TLS/SSH.' >&2
    exit 1
fi
for required in reqwest rustls rustls-graviola graviola russh russh-sftp; do
    grep -Fxq "$required" "$tmp/deps" || { echo "Missing $required" >&2; exit 1; }
done
echo 'Activated dependency check passed. Rust OS ABI wrappers (e.g. libc) are allowed.'
cargo check --locked --lib --target "$target"
cargo build --locked --lib --target "$target"
echo 'Android ARM64 crate checks and Rust library build passed. No APK linkage/device tests run.'
