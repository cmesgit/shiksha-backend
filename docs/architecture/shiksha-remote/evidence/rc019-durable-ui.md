# RC-019 — durable (large-file) transfers in the browser

**Date:** 2026-12-09. **Branches:** `rc019/durable-ui` in `shared` (off
`rc018/private-transfers`); `feat/rc019-durable-ui` in `shiksha-frontend`,
`shiksha-teacher-dashboard` and `shiksha-student-dashboard` (each off
`feat/rc018-private-transfers`). Backend unchanged apart from the e2e peer.

## What was built

All of it in the canonical `shared/src/**` files, synced to the three apps.

- **`collaborationService.js`** — `transferUploadParts`, `transferUploadComplete`,
  `putTransferPart` (a raw `fetch` PUT with `credentials: "omit"`: the signed
  URL is the whole authority, so no cookie/CSRF/Idempotency-Key rides along —
  a bucket would reject the headers and must not see the cookie) and
  `transferDownloadUrl`.
- **`AssistanceProvider.jsx`** — `uploading`/`scanning`/`ready` join the live
  states (a ready file stays listed until retention); `offerFile` passes
  `mode`; new actions `uploadParts`, `putPart`, `completeUpload`, `downloadUrl`.
- **`useFileTransfers.js`** — a file over 10 MB is offered `mode: "durable"`
  instead of being refused. After Accept, the sender's tab uploads part by
  part, fetching URLs **two at a time** so none outlives its 5-minute life,
  then `upload-complete`. A failed part ends the attempt and cancels on the
  server (a retry is a new offer and a new consent, as for realtime).
  `download(id)` re-reads the record and only navigates when the server says
  `download_available`; otherwise it says why. Outcomes now keep `reason`,
  `mode` and `scanState`.
- **`PrivateTransferPanel.jsx`** — durable cards for every state on both sides
  (offered → uploading → checking for viruses → ready with Download/Discard
  for the recipient, Withdraw for the sender); words for every durable-only
  ending (`malware_found`, `scan_failed`, `scan_unavailable`, `hash_mismatch`,
  `size_mismatch`, `storage_lost`, `upload_timeout`, `retention`,
  `disconnected`), pinned by a test against the server's vocabulary. 🔴 Only a
  durable file is ever called virus-checked; realtime offers still say they
  are not, and a test checks both.

Tests: teacher `vitest run` 153 → **169**, no new failures (the one failing
file is the pre-existing `node --test` `inputTransport.test.js`). `vite build`
green in all three apps; eslint clean on every changed file except five
pre-existing `AssistanceProvider.jsx` errors, identical on the base branch.

## Driven in a real browser

Same rig as `rc018-real-browser.md` (browser pane signed in as the seeded
owner, `run_browser_peer.py` as the other person, real LiveKit SFU), plus:
durable flag on, `COLLAB_DURABLE_STORAGE=local`, and a **clamd stand-in**
speaking real INSTREAM over TCP that answers `OK` unless the EICAR signature is
in the stream. Settings and stand-in were scratch files, not committed.

| Round | Result |
| --- | --- |
| Browser **receives** 12 MB (`E2E_PEER_MODE=durable-send`) | 10/10. Card read "A large file: it will be checked for viruses before you can download it", then "Checked for viruses — nothing found… until Wed, Dec 16". The page fetched the download with its own cookie: 12,583,035 bytes, SHA-256 identical to what the peer offered. The Download button navigated to exactly `/transfers/{id}/download/`. |
| Browser **sends** 13 MB (`durable-receive`) | **14/14**: durable mode chosen, no storage secrets in the offer, upload only after Accept, no LiveKit byte stream used, server hashed + scanned clean, the peer downloaded every byte, hash matched the browser's digest, served as attachment + nosniff. |
| Browser sends 11 MB with EICAR inside | Scanner flagged it; server `failed / malware_found`, object **deleted** (storage dir empty afterwards); sender's panel: "Blocked: the virus check found a threat. e2e_controller did not get it." |
| Withdraw / Discard of a ready file | Object deleted; panel wording fixed (below). |

The real download click was deliberately not performed (it would save a file
to the machine); the anchor's `click` was intercepted to read its target, and
the bytes were proven by the in-page fetch above.

## What it found

1. 🔴 **Withdrawing or discarding a ready file said "Cancelled before it
   arrived."** False — it had arrived and may have been downloaded. A clean
   scan on a cancelled durable transfer now reads "Removed. … can no longer
   download it." Fixed + tested.
2. 🔴 **A lapsed binding runs no transfer cascade.** Only an explicit
   page-leave (`DELETE binding`) or a SID change calls `fail_for_binding`. A
   sender whose tab or process dies mid-upload leaves the transfer
   `uploading` until the one-hour upload deadline is swept — and the
   recipient's card had no button. **UI fixed** (the durable recipient now has
   Stop in accepted/uploading/scanning). **Server not changed**: the right fix
   is the binding-expiry path ending transfers the way RC-016's `d4a54908` did
   for grants; proposed, not built. Realtime transfers share the gap but have
   their own short deadlines.
3. The e2e peer's `th()` takes no keyword arguments — a harness bug, fixed.

## Still not done

- Not run against a real clamd, a real S3/Spaces bucket, nginx's
  `X-Accel-Redirect` download path, or PostgreSQL.
- Not run between two human browsers.
- Still OFF: `collaboration_durable_transfers_enabled` defaults False, no
  `COLLAB_CLAMD_ADDRESS` anywhere, `VITE_ASSISTANCE_ENABLED` unset in deployed
  builds.

## How to run it again

```
# stack as in rc018-real-browser.md, with settings that add:
#   COLLAB_DURABLE_STORAGE="local"; COLLAB_DURABLE_ROOT=<dir>
#   COLLAB_CLAMD_ADDRESS="tcp://127.0.0.1:3399"   (real clamd, or a stand-in)
# and GlobalSettings.collaboration_durable_transfers_enabled = True
E2E_PEER_MODE=durable-send    E2E_PEER_SIZE=12583035 python e2e/run_browser_peer.py  # browser receives
E2E_PEER_MODE=durable-receive                        python e2e/run_browser_peer.py  # browser sends >10 MB
```
