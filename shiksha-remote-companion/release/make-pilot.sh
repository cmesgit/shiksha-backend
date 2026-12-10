#!/usr/bin/env bash
# Build an UNSIGNED pilot package of the companion (Windows x64): both programs,
# the launchers and README from release/pilot/, SHA256SUMS.txt, and a zip.
# For a small invited pilot only; see release/README.md and pilot/README.txt.
#
#   release/make-pilot.sh            builds, then packages into release/out/
#
# Runs on Windows (Git Bash). The release build goes into CARGO_TARGET_DIR,
# default D:\rt: under the repo's own target\ folder webrtc-sys hits Windows'
# 260-character path limit in release mode (WINDOWS_TODO 1.7).
#
# 🔴 Do not smoke-test the result on a PC paired with another server without
# an api-base.txt next to the launchers: with none, it talks to production.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd); root=$(dirname "$here")
export CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-'D:\rt'}
version=$(grep -A3 '^\[workspace.package\]' "$root/Cargo.toml" | grep -m1 '^version' | cut -d'"' -f2)
commit=$(git -C "$root" rev-parse --short HEAD)
[ -z "$(git -C "$root" status --porcelain -- .)" ] || echo "⚠ uncommitted changes: the package will not match $commit"

cargo build --release --manifest-path "$root/Cargo.toml" -p shiksha-companion -p shiksha-companion-watchdog
bin=$(cygpath -u "$CARGO_TARGET_DIR" 2>/dev/null || echo "$CARGO_TARGET_DIR")/release

name=shiksha-companion-$version-pilot-unsigned-win-x64
out=$here/out/$name
rm -rf "${out:?}" "$out.zip"; mkdir -p "$out"
cp "$bin/shiksha-companion.exe" "$bin/shiksha-companion-watchdog.exe" "$out/"
cp "$here/pilot/Start Shiksha Companion.cmd" "$here/pilot/Pair this computer.cmd" "$out/"
# The server's control PUBLIC key (manage.py print_control_public_key), if the
# release machine has one in release/out/ (gitignored). Without it the package
# shares screens but refuses control.
if [ -f "$here/out/trust-key.txt" ]; then
  cp "$here/out/trust-key.txt" "$out/"
else
  echo "⚠ no release/out/trust-key.txt: this package will refuse control"
fi

# Python, not sed/zip/sha256sum: Git Bash's sed drops CRLF, and Windows has no zip.
python - "$out" "$name" "$here/pilot/README.txt" "$version" <<'EOF'
import hashlib, os, sys, zipfile
out, name, readme, version = sys.argv[1:5]
CRLF, LF = chr(13) + chr(10), chr(10)
# The README goes out with CRLF whatever the checkout has (Notepad, older Windows).
text = open(readme, "rb").read().decode("utf-8").replace(CRLF, LF).replace("@VERSION@", version)
open(os.path.join(out, "README.txt"), "wb").write(text.replace(LF, CRLF).encode("utf-8"))
files = ["shiksha-companion.exe", "shiksha-companion-watchdog.exe",
         "Start Shiksha Companion.cmd", "Pair this computer.cmd", "README.txt"]
if os.path.exists(os.path.join(out, "trust-key.txt")):
    files.append("trust-key.txt")
with open(os.path.join(out, "SHA256SUMS.txt"), "wb") as f:
    for n in files:
        h = hashlib.sha256(open(os.path.join(out, n), "rb").read()).hexdigest()
        f.write(f"{h} *{n}{LF}".encode())  # LF: `sha256sum -c` in Git Bash chokes on CR
with zipfile.ZipFile(out + ".zip", "w", zipfile.ZIP_DEFLATED) as z:
    for n in files + ["SHA256SUMS.txt"]:
        z.write(os.path.join(out, n), f"{name}/{n}")
EOF
echo "pilot package $version from $commit: $out.zip"
echo "⚠ unsigned: SmartScreen warns; PCs with Smart App Control on cannot run it."
echo "⚠ remote control needs trust-key.txt (the server's control public key) next to the launchers."
