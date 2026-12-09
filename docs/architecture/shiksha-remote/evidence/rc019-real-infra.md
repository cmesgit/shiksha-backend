# RC-019 — durable transfers against real infrastructure (Linux)

**Date:** 2026-12-09. Everything here ran on the developer laptop: PostgreSQL
16.15 (the deployed major and minor), an S3-compatible server (moto 5.2.7 in
server mode, over real HTTP), nginx 1.24.0 and clamd 1.5.4 — both the
unmodified Ubuntu 24.04 packages, unpacked without root and run as the user.
The browser rounds used the rig from `rc018-real-browser.md` (browser pane
signed in as the seeded owner, `run_browser_peer.py` as the other person, a
real LiveKit SFU). Scratch configs lived in the session scratchpad, not here.

## Found and fixed

1. 🔴 **The second download of a file answered 500.** Every download wrote a
   `transfer.downloaded` audit row at the transfer's version, and the audit
   table allows one row per (resource, version, event). A ready file changes
   no version between downloads, so download #2 violated the constraint. A
   durable file is downloadable for days, so repeats are normal. Each
   download is now its own audited thing (`resource_type="transfer_download"`,
   `resource_version` = 1, 2, 3…, numbered under the transfer's row lock;
   the transfer's version kept in metadata). No migration. Test
   `RepeatDownloadTests` fails on the old code with the exact production
   traceback. Found only because the header check below downloaded a file a
   second time.
2. 🔴 **Behind `X-Accel-Redirect`, nginx drops Django's other headers.** It
   keeps Content-Type, Content-Disposition, Cache-Control, Expires and
   Set-Cookie; `Referrer-Policy: no-referrer` and
   `Cross-Origin-Resource-Policy: same-site` from `storage.harden()` never
   reached the browser. `nginx/default.conf` now adds both in the
   `/internal-transfers/` block. Re-checked against real nginx: all five
   security headers present.
3. **Bucket CORS was a written requirement nothing applied or checked.** With
   S3 the browser PUTs parts straight to the bucket; without a rule the
   preflight fails, and without `ExposeHeaders: ETag` the browser cannot read
   the receipt (S3 sends no JSON body to fall back on) — every large upload
   would fail at part 1. New `manage.py durable_bucket_cors` shows the
   current rule and whether it suffices; `--apply` writes the narrowest rule
   that works (collaboration origins only, `PUT` only, `content-type` only,
   `ExposeHeaders: ETag`). It refuses a wildcard origin and refuses to
   overwrite rules it did not write unless `--force`. 7 tests.

## PostgreSQL 16.15

- RC-019's migrations (`sessions_app.0022`, `global_settings.0024`) **apply,
  reverse and re-apply** on a fresh PG database; the partial unique index
  comes out as `UNIQUE (storage_key) WHERE NOT storage_key = ''`;
  `makemigrations --check` clean. (The full chain still cannot run on PG
  because of the pre-existing `quizzes` defect recorded in
  `config/settings_test_pg.py`; these two apps' chains do.)
- **165 transfer tests green on PG** (RC-017 + RC-019 + the race harness).
- **Three new races** in `tests_collaboration_races.py::DurableTransferRaceTest`:
  two starts for the last of a sender's quota → exactly one reserves (the
  other `quota_exceeded`); one upload completed twice at once → quarantined
  once; withdrawal racing the clean verdict → always ends `cancelled` with
  the object queued for deletion, never a Download button for a file being
  deleted. **Mutation check:** with the quota lock removed the quota race
  failed 2 runs in 3 (both reservations landed); restored, it passes.

## S3 over real HTTP

Backend on `COLLAB_DURABLE_STORAGE="s3"` against the S3 server; bucket CORS
set by the new command (reported `MISSING` before, `OK` after).

| Round | Result |
| --- | --- |
| Browser sends 19 MB | **13/13 + the S3 download check**: the browser preflighted and PUT 3 parts directly to the bucket and read each ETag through the CORS rule; the server completed the multipart upload, scanned, and the peer got 19,922,949 identical bytes via the 302 to a presigned GET. |
| Browser receives 12 MB | 10/10; the browser's own session got the redirect from the download route. |
| Withdraw + Discard | bucket empty: 0 objects, 0 open multipart uploads. |
| Sender crashes mid-upload | transfer `failed / disconnected`, the half-finished **multipart upload aborted** (1 open → 0). |

**Known difference, not a bug:** a bucket cannot send
`X-Content-Type-Options: nosniff` (S3 has no per-request override for it).
The S3 path instead serves a forced attachment with a forced safe
Content-Type and `no-store`, from the bucket's host — never the app's
origin — after a `nosniff` 302 from the API. The peer's check now says which
of the two paths it verified.

**Limit of this evidence:** moto allows every cross-origin request when a
bucket has *no* CORS rule, unlike real S3/Spaces; so this proves the rule
works, not that its absence fails. That half rests on S3's documented
behaviour.

## nginx 1.24.0 (`X-Accel-Redirect`, local storage)

The repo's `/internal-transfers/` block, verbatim, in front of daphne with
`MEDIA_SERVED_BY_NGINX=True`. The internal location answers 404 to a direct
request. Browser sends 11 MB → **14/14**; nginx itself streamed all
11,534,657 bytes. A filename with spaces and parentheses survives in both
`filename=` and `filename*=`. `Cache-Control: no-store` arrives twice (Django
and nginx) — identical values, harmless.

## clamd 1.5.4 (real engine)

Run with an untuned config and a one-line custom signature for the EICAR test
string, deliberately **instead of** the ~250 MB official database (and its
~1.2 GB RAM): the engine, the INSTREAM protocol and the size limits are what
was in question, not ClamAV's signature coverage.

- clean data → clean; EICAR found at every offset tried (2, 20, 24, 26, 28,
  40, 90 MB) — nothing past some prefix goes unscanned.
- **clamd 1.5's default `StreamMaxLength` is exactly 100 MiB** — the same as
  `durable_transfer_max_bytes`. 100 MiB scans; 100 MiB + 1 byte is refused
  (`INSTREAM size limit exceeded. ERROR` → `ScannerRefused` → fails closed as
  `scan_failed`), even with EICAR beyond the limit. 🔴 **So raising the file
  limit above 100 MiB requires raising clamd's `StreamMaxLength` too** (§5's
  `110M` already covers today's limit).
- Browser rounds with the real clamd behind real nginx: a clean 15 MB file
  → 14/14; a 14 MB file with EICAR 13 MB in → `failed / malware_found`, the
  panel read "Blocked: the virus check found a threat."

## Still not done

- Not against DigitalOcean Spaces itself, nor with the official ClamAV
  signature database loaded (memory on the boxes: prod ~0.5 GB free).
- Not run between two human browsers.
- Still OFF everywhere.
