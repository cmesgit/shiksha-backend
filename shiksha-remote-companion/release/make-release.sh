#!/usr/bin/env bash
# Package one companion release (RC-028). Runs on the RELEASE machine, which
# holds the offline release key. Never on a server, never in CI with secrets.
#
#   release/make-release.sh <installer> <version> <sequence> <channel> <base-url> <release-key> [--recovery]
#
# Produces, next to the installer, in release/out/<version>/:
#   <installer>            Authenticode-signed if a certificate is configured
#                          (see sign-windows.sh), otherwise left unsigned and
#                          the manifest says so — pilot builds only.
#   manifest.json + .sig   the signed update manifest (Ed25519, offline key)
#   SHA256SUMS             checksums of everything shipped
#   dependencies.json      every crate + version + licence + source in the build
#                          (from `cargo metadata`; a dependency list, not CycloneDX)
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd); root=$(dirname "$here")
[ $# -ge 6 ] || { sed -n '4,6p' "$0"; exit 2; }
installer=$1 version=$2 sequence=$3 channel=$4 base_url=${5%/} key=$6; shift 6
recovery=${1:-}

name=$(basename "$installer")
out=$here/out/$version; mkdir -p "$out"
cp "$installer" "$out/$name"

if "$here/sign-windows.sh" "$out/$name"; then authenticode=signed; else authenticode=unsigned; fi

tool="cargo run -q --manifest-path $root/Cargo.toml -p shiksha-companion-updater --bin shiksha-release --"
kid=$($tool keyinfo "$key" 2>/dev/null || true)
args=(--artifact "$out/$name" --version "$version" --sequence "$sequence" --os windows --arch x64
      --channel "$channel" --url "$base_url/$version/$name")
[ "$authenticode" = unsigned ] && args+=(--unsigned)
[ "$recovery" = --recovery ] && args+=(--recovery)
$tool manifest "${args[@]}" > "$out/manifest.json"
$tool sign "$key" "$kid" "$out/manifest.json" > "$out/manifest.sig"

(cd "$root" && cargo metadata --format-version 1 --locked 2>/dev/null) | python3 -c '
import json,sys
m=json.load(sys.stdin)
deps=sorted(({"name":p["name"],"version":p["version"],"license":p.get("license"),"source":p.get("source")} for p in m["packages"]),key=lambda d:(d["name"],d["version"]))
json.dump({"format":"shiksha-dependency-list/1","packages":deps},sys.stdout,indent=1)' > "$out/dependencies.json"

(cd "$out" && sha256sum "$name" manifest.json manifest.sig dependencies.json > SHA256SUMS)
echo "release $version (sequence $sequence, $channel, installer $authenticode) in $out"
[ "$authenticode" = unsigned ] && echo "⚠ unsigned installer: Windows SmartScreen will warn. Pilot only." || true
