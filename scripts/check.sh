#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
cargo fmt --all --check
cargo clippy --workspace --locked --all-targets -- -D warnings
cargo test --workspace --locked
if [[ "${CLAVIS_TEST_DOCUMENTS:-0}" == 1 ]]; then
    cargo test --locked -p clavis-local --test workspace -- --ignored
fi
if [[ "${CLAVIS_TEST_SECCOMP:-0}" == 1 ]]; then
    cargo test --locked -p clavis-local --test execution readonly -- --ignored
fi
if [[ "${CLAVIS_TEST_UNIX:-0}" == 1 ]]; then
    cargo test --locked --test daemon unix_listener_auth -- --ignored
fi
if [[ "${CLAVIS_TEST_SEMANTIC:-0}" == 1 ]]; then
    : "${CLAVIS_RUST_ANALYZER:?set the absolute path to rust-analyzer}"
    cargo test --locked --test repository semantic:: -- --ignored
    cargo test --locked --test repository cargo::rename_across_real_packages -- --ignored
fi
