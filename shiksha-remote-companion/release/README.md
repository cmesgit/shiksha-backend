# Releasing the companion (RC-028)

Two separate signatures, for two separate jobs:

| | What it proves | Who holds the key | Cost |
| --- | --- | --- | --- |
| **Update manifest** (Ed25519) | "this installer is a Shiksha release, newer than yours" — checked by the companion's own updater (`crates/updater`) | an **offline** release key you generate once | free |
| **Authenticode** (Windows) | "this program comes from <your company>" — checked by Windows SmartScreen and antivirus | a code-signing certificate **you buy** | ~$10/mo (Azure Trusted Signing) or $200–400/yr (CA) |

Without Authenticode the companion still runs: Windows shows "Windows protected
your PC" → **More info → Run anyway** once. Fine for a pilot, not for students
at large. The manifest says `"authenticode": "unsigned"`, and only a build
compiled with `allow_unsigned_artifact` accepts it.

## Unsigned pilot package (today)

`release/make-pilot.sh` builds the companion and the watchdog in release mode and packages them with the launchers and README from `release/pilot/`. The output is `release/out/shiksha-companion-<version>-pilot-unsigned-win-x64.zip`, with a `SHA256SUMS.txt` inside.

- It needs no installer, no release key and no certificate. It's for a small invited pilot only.
- Remote control needs `trust-key.txt` next to the launchers: the production server's control public key, from `manage.py print_control_public_key`.
- PCs with Smart App Control turned on can't run it.
- 🔴 Smoke-test it only with an `api-base.txt` pointing at a local server. Without one it talks to production, and a PC paired elsewhere would send that pairing's refresh token there.

## One-time setup (owner)

1. **Release key.** On an offline machine:
   `cargo run -p shiksha-companion-updater --bin shiksha-release -- keygen /media/usb/shiksha-release.key`
   It prints a `kid` and a line to paste into `PINNED_RELEASE_KEYS` in
   `crates/updater/src/lib.rs`. Until that list has a key, **every update is
   refused** (by design). Keep the key file offline; back it up twice. Losing it
   means shipping a new companion by hand; leaking it means anyone can push code
   to every PC that runs the companion.
2. **Certificate (later).** Set the variables at the top of `sign-windows.sh`
   (Azure Trusted Signing or a `.pfx`). Nothing else changes.

## Each release

```
release/make-release.sh <installer.exe> <version> <sequence> <channel> <base-url> <release-key>
```

* `sequence` must be higher than every release before it, on that channel.
  The updater refuses anything else, so an old release can never be replayed.
* Going back to older code: a NEW sequence plus `--recovery`.
* Output in `release/out/<version>/` (gitignored): the installer, `manifest.json`,
  `manifest.sig`, `SHA256SUMS`, `dependencies.json`. Upload all of it to
  `<base-url>/<version>/`.

## What the updater enforces (tested in `crates/updater/src/tests.rs`)

Pinned key only; tampered, replayed, downgraded, expired, not-yet-valid,
overlong (>90 days), wrong-platform, wrong-channel and too-new-protocol
manifests are rejected; unknown fields are refused; the installer name and
URL are constrained; the download must match the signed size and SHA-256
(cut off at the signed size, never staged otherwise); nothing installs while
the screen is shared or someone is in control.

## Not done here (needs Windows)

* Building the installer itself (the companion links a Windows-only WebRTC
  build) and its per-user install/uninstall.
* WinVerifyTrust on the staged installer before running it, when the manifest
  says `signed`.
* Wiring the updater into the app (background download, visible notice, install
  after sharing stops) and measuring installer/installed size, RAM and startup
  on reference hardware.
