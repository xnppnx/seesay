#!/usr/bin/env bash
# Cross-build Paradee-zh v2.0.0 native C ABI for CardputerZero (aarch64, Cortex-A53).
#
# Run in CI on ubuntu-24.04 (or any Linux host with crossbuild-essential-arm64).
# Output: payload/bin/libparadee_ffi.so, then fetch-offline-payload.sh / CMake
# packages it into /usr/share/seesay/paradee/ or /usr/share/seesay/payload/bin/.
#
# Device baseline (measured 2026-11-18, project MEMORY.md):
#   Cortex-A53 0xd03, ARMv8-A, features: fp asimd evtstrm crc32 cpuid
#   NO asimdhp / dotprod / fp16 / sve; glibc 2.41; Debian 13 trixie.
# matrixmultiply 0.3.11 uses baseline NEON only (runtime feature detection),
# so targeting aarch64-unknown-linux-gnu without +fp16/+dotprod is safe.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
WORK="${PARADEE_SRC_DIR:-$ROOT/../research/paradee-local-test/tools/paradee-zh-2.0.0}"
OUT_BIN="$ROOT/payload/bin"
mkdir -p "$OUT_BIN"

if [ ! -f "$WORK/native/Cargo.toml" ]; then
  echo "ERROR: Paradee v2.0.0 source not found at $WORK (set PARADEE_SRC_DIR)" >&2
  exit 1
fi

export CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER="${CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER:-aarch64-linux-gnu-gcc}"
# Rust aarch64-unknown-linux-gnu baseline is ARMv8-A (no asimdhp/dotprod/fp16).
export RUSTFLAGS="-C target-feature=-fp16,-dotprod,-i8mm,-sve,-sve2"

cd "$WORK/native"
cargo build --release --target aarch64-unknown-linux-gnu -p paradee-ffi
SO="target/aarch64-unknown-linux-gnu/release/libparadee_ffi.so"
cp -f "$SO" "$OUT_BIN/libparadee_ffi.so"

echo "== Verify ISA / glibc =="
# Must NOT contain ARMv8.2+ instructions (fp16/dotprod/i8mm/sve).
if aarch64-linux-gnu-objdump -d "$OUT_BIN/libparadee_ffi.so" | grep -Ei '\b(fmlal|sdot|udot|smmla|ummla|fmmla|ld1b\s+z|ptrue)\b' | head -5; then
  echo "WARN: review the above instructions for A53 compatibility"
fi
aarch64-linux-gnu-readelf -A "$OUT_BIN/libparadee_ffi.so" | head -20 || true
aarch64-linux-gnu-objdump -T "$OUT_BIN/libparadee_ffi.so" | grep -o 'GLIBC_[0-9.]*' | sort -Vu | tail -5
ls -la "$OUT_BIN/libparadee_ffi.so"
echo "Paradee FFI cross-build done."
