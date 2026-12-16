#!/usr/bin/env bash
# Deterministic, 100% offline zero-dependency build & verification script for
# surebet-scanner's native Rust accelerator (macOS ARM64 .dylib & Linux x86_64 .so).
# MSRV: Rust 1.85.0 (compatible with Debian 13 trixie `apt install rustc`).
#
# Usage:
#   ./tools/build_native.sh          # Build optimized cdylib -> native/build/lib_surebet_native.{dylib,so}
#   ./tools/build_native.sh --test   # Build & run Rust unit tests (debug-assertions + overflow-checks)
#   ./tools/build_native.sh --clippy # Run clippy-driver with -D warnings
#   ./tools/build_native.sh --asan   # Compile staticlib + C11 ASan+UBSan FFI harness and run it
#   ./tools/build_native.sh --all    # Run release build + --test + --clippy + --asan

set -euo pipefail
unset SOURCE_SHA256 SUREBET_NATIVE_SOURCE_SHA256

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
NATIVE_DIR="${REPO_ROOT}/native"
SRC_ROOT="${NATIVE_DIR}/src/lib.rs"
INCLUDE_DIR="${NATIVE_DIR}/include"
BUILD_DIR="${NATIVE_DIR}/build"
HARNESS_C="${NATIVE_DIR}/tests/ffi_asan_harness.c"

UNAME_S="$(uname -s)"
case "${UNAME_S}" in
    Darwin)
        LIB_EXT="dylib"
        ASAN_EXTRA_LIBS=()
        ;;
    Linux)
        LIB_EXT="so"
        ASAN_EXTRA_LIBS=(-lpthread -ldl -lm)
        ;;
    *)
        echo "Unsupported OS: ${UNAME_S}" >&2
        exit 1
        ;;
esac

OUT_LIB="${BUILD_DIR}/lib_surebet_native.${LIB_EXT}"
TEST_BIN="${BUILD_DIR}/surebet_native_tests"
CLIPPY_OUT="${BUILD_DIR}/lib_surebet_native_clippy.${LIB_EXT}"
ASAN_STATIC="${BUILD_DIR}/libsurebet_native_asan.a"
HARNESS_BIN="${BUILD_DIR}/ffi_asan_harness"

cleanup() {
    rm -f "${TEST_BIN}" "${CLIPPY_OUT}" "${ASAN_STATIC}" "${HARNESS_BIN}"
    rm -rf "${HARNESS_BIN}.dSYM" "${TEST_BIN}.dSYM"
}
trap cleanup EXIT INT TERM

mkdir -p "${BUILD_DIR}"

require_tool() {
    local tool="$1"
    local hint="$2"
    if ! command -v "${tool}" >/dev/null 2>&1; then
        echo "Error: required tool '${tool}' not found in PATH. ${hint}" >&2
        exit 127
    fi
}

resolve_rustc() {
    if [[ -n "${RUSTC:-}" ]] && [[ -x "${RUSTC}" ]]; then
        return 0
    fi
    if command -v rustc >/dev/null 2>&1; then
        RUSTC="$(command -v rustc)"
        return 0
    fi
    if [[ -x "/usr/local/bin/rustc" ]]; then
        RUSTC="/usr/local/bin/rustc"
        return 0
    fi
    if [[ -n "${HOME:-}" ]] && [[ -x "${HOME}/.cargo/bin/rustc" ]]; then
        RUSTC="${HOME}/.cargo/bin/rustc"
        return 0
    fi
    echo "Error: required tool 'rustc' not found in PATH, /usr/local/bin/rustc, or \$HOME/.cargo/bin/rustc. Install Rust >= 1.85.0 (e.g. apt install rustc on Debian 13, or rustup)." >&2
    exit 127
}

resolve_clippy() {
    if [[ -n "${CLIPPY_DRIVER:-}" ]] && [[ -x "${CLIPPY_DRIVER}" ]]; then
        return 0
    fi
    if command -v clippy-driver >/dev/null 2>&1; then
        CLIPPY_DRIVER="$(command -v clippy-driver)"
        return 0
    fi
    if [[ -x "/usr/local/bin/clippy-driver" ]]; then
        CLIPPY_DRIVER="/usr/local/bin/clippy-driver"
        return 0
    fi
    if [[ -n "${HOME:-}" ]] && [[ -x "${HOME}/.cargo/bin/clippy-driver" ]]; then
        CLIPPY_DRIVER="${HOME}/.cargo/bin/clippy-driver"
        return 0
    fi
    echo "Error: required tool 'clippy-driver' not found in PATH, /usr/local/bin/clippy-driver, or \$HOME/.cargo/bin/clippy-driver. Install clippy (rustup component add clippy; Debian apt rustc may omit clippy-driver)." >&2
    exit 127
}

# Deterministic SHA-256 hex digest over sorted native/include/surebet_native.h + native/src/**/*.rs.
# Must match surebet/_native_accel.py::_expected_source_fingerprint() byte-for-byte.
compute_source_sha256() {
    local files=()
    local rel
    if [[ -f "${INCLUDE_DIR}/surebet_native.h" ]] && [[ ! -L "${INCLUDE_DIR}/surebet_native.h" ]]; then
        files+=("native/include/surebet_native.h")
    fi
    if [[ -d "${NATIVE_DIR}/src" ]]; then
        while IFS= read -r rel; do
            [[ -n "${rel}" ]] && files+=("${rel}")
        done < <(cd "${REPO_ROOT}" && LC_ALL=C find native/src -type f -name '*.rs' 2>/dev/null | LC_ALL=C sort)
    fi

    if [[ ${#files[@]} -eq 0 ]]; then
        echo "Error: no native source files found under ${NATIVE_DIR}" >&2
        exit 1
    fi

    local hash_cmd=""
    if command -v sha256sum >/dev/null 2>&1; then
        hash_cmd="sha256sum"
    elif command -v shasum >/dev/null 2>&1; then
        hash_cmd="shasum -a 256"
    elif command -v python3 >/dev/null 2>&1; then
        python3 - "${REPO_ROOT}" "${files[@]}" <<'PY'
import hashlib, os, sys
root = sys.argv[1]
h = hashlib.sha256()
for rel in sorted(sys.argv[2:]):
    with open(os.path.join(root, rel), "rb") as f:
        fh = hashlib.sha256(f.read()).hexdigest()
    h.update(f"{fh}  {rel}\n".encode("ascii"))
print(h.hexdigest())
PY
        return 0
    else
        echo "Error: required tool 'sha256sum', 'shasum', or 'python3' not found to compute source SHA-256." >&2
        exit 127
    fi

    local manifest=""
    local fhash
    for rel in "${files[@]}"; do
        fhash="$((cd "${REPO_ROOT}" && ${hash_cmd} "${rel}") | awk '{print $1}')"
        manifest+="${fhash}  ${rel}"$'\n'
    done
    printf '%s' "${manifest}" | ${hash_cmd} | awk '{print $1}'
}

ensure_source_sha256() {
    SOURCE_SHA256="$(compute_source_sha256)"
}

now_ms() {
    if command -v python3 >/dev/null 2>&1; then
        python3 -c 'import time; print(time.time_ns() // 1_000_000)'
    else
        echo 0
    fi
}

do_build() {
    resolve_rustc
    ensure_source_sha256
    local t0 t1 elapsed
    t0="$(now_ms)"
    SUREBET_NATIVE_SOURCE_SHA256="${SOURCE_SHA256}" "${RUSTC}" --edition=2021 \
        --crate-name surebet_native \
        --crate-type cdylib \
        -C opt-level=3 \
        -C lto=thin \
        -C codegen-units=1 \
        -D warnings \
        -o "${OUT_LIB}" \
        "${SRC_ROOT}"
    chmod 0755 "${OUT_LIB}"
    t1="$(now_ms)"
    elapsed=$((t1 - t0))
    echo "[build] OK (${elapsed} ms, sha256=${SOURCE_SHA256:0:16}...) -> ${OUT_LIB}"
}

do_test() {
    resolve_rustc
    ensure_source_sha256
    local t0 t1 elapsed
    t0="$(now_ms)"
    SUREBET_NATIVE_SOURCE_SHA256="${SOURCE_SHA256}" "${RUSTC}" --edition=2021 \
        --crate-name surebet_native \
        --test \
        -C debug-assertions=yes \
        -C overflow-checks=yes \
        -D warnings \
        -o "${TEST_BIN}" \
        "${SRC_ROOT}"
    t1="$(now_ms)"
    elapsed=$((t1 - t0))
    echo "[test] compiled (${elapsed} ms), running unit tests..."
    "${TEST_BIN}"
}

do_clippy() {
    resolve_clippy
    ensure_source_sha256
    local t0 t1 elapsed
    t0="$(now_ms)"
    SUREBET_NATIVE_SOURCE_SHA256="${SOURCE_SHA256}" CARGO_PKG_RUST_VERSION=1.85.0 "${CLIPPY_DRIVER}" --edition=2021 \
        --crate-name surebet_native \
        --crate-type cdylib \
        -D warnings \
        -D clippy::incompatible_msrv \
        -o "${CLIPPY_OUT}" \
        "${SRC_ROOT}"
    t1="$(now_ms)"
    elapsed=$((t1 - t0))
    echo "[clippy] OK (${elapsed} ms, 0 warnings, MSRV 1.85.0)"
}

do_asan() {
    resolve_rustc
    ensure_source_sha256
    require_tool cc "Install a C11 compiler with ASan/UBSan support (clang or gcc)."
    local t0 t1 elapsed
    t0="$(now_ms)"
    SUREBET_NATIVE_SOURCE_SHA256="${SOURCE_SHA256}" "${RUSTC}" --edition=2021 \
        --crate-name surebet_native \
        --crate-type staticlib \
        -C opt-level=1 \
        -C debuginfo=2 \
        -C debug-assertions=yes \
        -C overflow-checks=yes \
        -D warnings \
        -o "${ASAN_STATIC}" \
        "${SRC_ROOT}"
    cc -std=c11 -O1 -g \
        -Wall -Wextra -Werror \
        -fsanitize=address,undefined \
        -fno-omit-frame-pointer \
        -I"${INCLUDE_DIR}" \
        "${HARNESS_C}" \
        "${ASAN_STATIC}" \
        ${ASAN_EXTRA_LIBS[@]+"${ASAN_EXTRA_LIBS[@]}"} \
        -o "${HARNESS_BIN}"
    t1="$(now_ms)"
    elapsed=$((t1 - t0))
    echo "[asan] compiled (${elapsed} ms), running C11 ASan+UBSan FFI harness..."
    ASAN_OPTIONS=detect_leaks=0:halt_on_error=1 UBSAN_OPTIONS=print_stacktrace=1:halt_on_error=1 "${HARNESS_BIN}"
}

if [[ $# -eq 0 ]]; then
    do_build
    exit 0
fi

RUN_BUILD=0
RUN_TEST=0
RUN_CLIPPY=0
RUN_ASAN=0

for arg in "$@"; do
    case "${arg}" in
        --build)  RUN_BUILD=1 ;;
        --test)   RUN_TEST=1 ;;
        --clippy) RUN_CLIPPY=1 ;;
        --asan)   RUN_ASAN=1 ;;
        --all)
            RUN_BUILD=1
            RUN_TEST=1
            RUN_CLIPPY=1
            RUN_ASAN=1
            ;;
        -h|--help)
            sed -n '2,12p' "$0"
            exit 0
            ;;
        *)
            echo "Unknown argument: ${arg}" >&2
            exit 2
            ;;
    esac
done

[[ ${RUN_BUILD} -eq 1 ]]  && do_build
[[ ${RUN_TEST} -eq 1 ]]   && do_test
[[ ${RUN_CLIPPY} -eq 1 ]] && do_clippy
[[ ${RUN_ASAN} -eq 1 ]]   && do_asan
exit 0
