#!/usr/bin/env bash
# Build exactly the frozen xcagi_core source in the CVM-compatible official image.
set -euo pipefail
source_dir="${1:?native source path}"
out="${2:?wheel output directory}"
source_sha="${3:?frozen source SHA}"
tool_sha="${4:?trusted pack tooling SHA}"
root="$(git -C "$source_dir" rev-parse --show-toplevel)"
[[ "$(git -C "$root" rev-parse HEAD)" == "$source_sha" ]]
git -C "$root" diff --quiet "$source_sha" -- xc/packages/xcagi_core
[[ -z "$(git -C "$root" ls-files --others --exclude-standard -- xc/packages/xcagi_core)" ]]
source_tree="$(git -C "$root" rev-parse "$source_sha:xc/packages/xcagi_core")"
image='quay.io/pypa/manylinux_2_28_x86_64@sha256:277f0f39fe27975b3e40beaab66f459089f574bd0429b84baa319052a9fada8a'
verifier="$(cd "$(dirname "$0")" && pwd)/verify_fhd_native.py"
snapshot=$(mktemp -d "${TMPDIR:-/tmp}/xcagi-native-source.XXXXXX")
trap 'rm -rf -- "$snapshot"' EXIT
git -C "$root" archive "$source_sha:xc/packages/xcagi_core" | tar -xf - -C "$snapshot"
mkdir -p "$out"
[[ -z "$(find "$out" -mindepth 1 -maxdepth 1 -print -quit)" ]]
# No production credentials or host directories are passed into the builder.
docker run --rm -i --platform linux/amd64 --user "$(id -u):$(id -g)" \
  --mount "type=bind,source=$snapshot,target=/source,readonly" \
  --mount "type=bind,source=$(cd "$out" && pwd),target=/out" \
  --mount "type=bind,source=$verifier,target=/verify_fhd_native.py,readonly" \
  -e SOURCE_SHA="$source_sha" -e TOOL_SHA="$tool_sha" -e SOURCE_TREE="$source_tree" -e ABI_IMAGE="$image" \
  --entrypoint /bin/bash "$image" -seu <<'BUILD'
set -o pipefail
[[ "$(uname -m)" == x86_64 ]]
[[ "$(getconf GNU_LIBC_VERSION)" == 'glibc 2.28' ]]
export HOME=/tmp/xcagi-native-home
mkdir -p "$HOME" /tmp/xcagi-rust /tmp/xcagi-source
cp -a /source/. /tmp/xcagi-source/
cd /tmp
# Official Rust distribution components, exact immutable version and verified SHA256.
while read -r digest archive; do
  curl -fsSL --retry 3 --max-time 180 "https://static.rust-lang.org/dist/$archive" -o "$archive"
  printf '%s  %s\n' "$digest" "$archive" | sha256sum -c -
  tar -xJf "$archive"
  "${archive%.tar.xz}/install.sh" --prefix=/tmp/xcagi-rust --disable-ldconfig
  rm -rf -- "$archive" "${archive%.tar.xz}"
done <<'RUST'
7d7fa1d0cfb0fab71a956bb78f41107202c17f30ab56c45288e869a37fd9633d rustc-1.96.0-x86_64-unknown-linux-gnu.tar.xz
dee75c3c8f9f600ad75bc0c93249e767d3047845a4dd668327ce43ab039ba266 cargo-1.96.0-x86_64-unknown-linux-gnu.tar.xz
c09c7c646248f14f473f5f7a029af15ee57c3a9f9bc93dfa72d9621938586b82 rust-std-1.96.0-x86_64-unknown-linux-gnu.tar.xz
RUST
export PATH=/tmp/xcagi-rust/bin:$PATH
rustc --version | grep '^rustc 1\.96\.0 '
cargo --version | grep '^cargo 1\.96\.0 '
python=/opt/python/cp311-cp311/bin/python
"$python" -m pip install --no-deps --target /tmp/xcagi-build-tools maturin==1.12.6
cd /tmp/xcagi-source
maturin=/tmp/xcagi-build-tools/bin/maturin
[[ -x "$maturin" ]]
"$maturin" --version | grep -Fx "maturin 1.12.6"
"$maturin" build --release --locked --compatibility manylinux_2_28 --interpreter "$python" --out /out
shopt -s nullglob
wheels=(/out/*.whl)
[[ ${#wheels[@]} == 1 ]]
"$python" -m pip install --no-deps --no-index --target /tmp/xcagi-native-smoke "${wheels[0]}"
"$python" -I - <<'PY'
import sys
sys.path.insert(0, '/tmp/xcagi-native-smoke')
import xcagi_core
from xcagi_core import ToolLedger
ledger = ToolLedger.memory()
assert ledger.scope('native-abi-smoke', '') == 'native-abi-smoke'
assert ledger.read('native-abi-smoke', False) is None
PY
"$python" /verify_fhd_native.py --wheel "${wheels[0]}" \
  --elf /tmp/xcagi-native-smoke/xcagi_core/xcagi_core.abi3.so \
  --receipt /out/native-build-receipt.json --source-sha "$SOURCE_SHA" \
  --tool-sha "$TOOL_SHA" --source-tree "$SOURCE_TREE" --image "$ABI_IMAGE"
BUILD
