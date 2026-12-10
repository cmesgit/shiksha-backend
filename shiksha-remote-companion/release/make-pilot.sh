#!/usr/bin/env bash
# Build the UNSIGNED download of the companion (Windows x64): both programs, the
# README from release/pilot/, SHA256SUMS.txt, and a zip. Double-clicking
# shiksha-companion.exe opens its window (crates/app/src/gui.rs).
#
# The production server's control PUBLIC key is built into the exe
# (SHIKSHA_TRUST_KEY), read from release/out/trust-key.txt (gitignored; from
# `manage.py print_control_public_key` on production). Without it the build
# stops: a download that refuses every control request helps nobody.
#
#   release/make-pilot.sh            builds, then packages into release/out/
#
# Runs on Windows (Git Bash). The release build goes into CARGO_TARGET_DIR,
# default D:\rt: under the repo's own target\ folder webrtc-sys hits Windows'
# 260-character path limit in release mode (WINDOWS_TODO 1.7).
#
# 🔴 Do not smoke-test the result without an api-base.txt next to the exe naming
# a local server: with none, it talks to production.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd); root=$(dirname "$here")
export CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-'D:\rt'}
version=$(grep -A3 '^\[workspace.package\]' "$root/Cargo.toml" | grep -m1 '^version' | cut -d'"' -f2)
commit=$(git -C "$root" rev-parse --short HEAD)
[ -z "$(git -C "$root" status --porcelain -- .)" ] || echo "⚠ uncommitted changes: the package will not match $commit"

trust=$(tr -dc 'A-Za-z0-9_-' < "$here/out/trust-key.txt" 2>/dev/null || true)
[[ "$trust" =~ ^[A-Za-z0-9_-]{43}$ ]] || { echo "✖ release/out/trust-key.txt is missing or not a 43-character key"; exit 1; }
export SHIKSHA_TRUST_KEY=$trust
cargo build --release --manifest-path "$root/Cargo.toml" -p shiksha-companion -p shiksha-companion-watchdog
bin=$(cygpath -u "$CARGO_TARGET_DIR" 2>/dev/null || echo "$CARGO_TARGET_DIR")/release

name=shiksha-companion-$version-windows-x64
out=$here/out/$name
rm -rf "${out:?}" "$out.zip"; mkdir -p "$out"
cp "$bin/shiksha-companion.exe" "$bin/shiksha-companion-watchdog.exe" "$out/"

# Python, not sed/zip/sha256sum: Git Bash's sed drops CRLF, and Windows has no zip.
python - "$out" "$name" "$here/pilot/README.txt" "$version" <<'EOF'
import hashlib, os, sys, zipfile
out, name, readme, version = sys.argv[1:5]
CRLF, LF = chr(13) + chr(10), chr(10)
# The README goes out with CRLF whatever the checkout has (Notepad, older Windows).
text = open(readme, "rb").read().decode("utf-8").replace(CRLF, LF).replace("@VERSION@", version)
open(os.path.join(out, "README.txt"), "wb").write(text.replace(LF, CRLF).encode("utf-8"))
files = ["shiksha-companion.exe", "shiksha-companion-watchdog.exe", "README.txt"]
with open(os.path.join(out, "SHA256SUMS.txt"), "wb") as f:
    for n in files:
        h = hashlib.sha256(open(os.path.join(out, n), "rb").read()).hexdigest()
        f.write(f"{h} *{n}{LF}".encode())  # LF: `sha256sum -c` in Git Bash chokes on CR
with zipfile.ZipFile(out + ".zip", "w", zipfile.ZIP_DEFLATED) as z:
    for n in files + ["SHA256SUMS.txt"]:
        z.write(os.path.join(out, n), f"{name}/{n}")
EOF
# The exe must carry the key: its text is in the binary as plain ASCII.
grep -q "$trust" "$out/shiksha-companion.exe" || { echo "✖ the built exe does not contain the trust key"; exit 1; }
echo "package $version from $commit: $out.zip"
echo "⚠ unsigned: SmartScreen warns; PCs with Smart App Control on cannot run it."
