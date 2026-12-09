# RC-019 evidence — durable quarantine transfers (backend)

Date: 9 December 2026. Branch `docs/shiksha-remote-plan-on-dev`
(worktree `~/workspace/projects/worktrees/remote-be`). **Backend only. Ships
OFF, and cannot be switched on yet — no scanner host exists.**

## 1. Owner decisions taken before code (9 Dec 2026)

| Question | Decision |
| --- | --- |
| Where quarantined files live | **Build both** backends; deployment picks with `COLLAB_DURABLE_STORAGE`. `local` = a private directory on the box; `s3` = a private S3-compatible bucket (DigitalOcean Spaces). The existing Bunny `shiksha` zone is **ruled out**: it is shared by dev and prod and sits behind a public CDN. |
| How scanning runs | **Pluggable, ClamAV later.** A clamd client (INSTREAM over unix/TCP) is built; `COLLAB_CLAMD_ADDRESS` is unset everywhere, so durable offers are refused. clamd needs ~1.2 GB RAM; prod has ~0.5 GB free and dev 2 GB total, so hosting is a separate decision. |
| Limits | Spec defaults: 100 MiB/file, 1 GiB held per sender, 7-day retention — `GlobalSettings.durable_transfer_*`. |

## 2. What was built

| Piece | Where |
| --- | --- |
| States `uploading → scanning → ready`, storage/scan columns | `sessions_app/models.py` `FileTransfer`; migration `sessions_app/0022_durable_transfers` |
| Flag + three limits | `global_settings/models.py`; migration `global_settings/0024_durable_transfers` |
| Both storage backends, part tokens, safe download headers, root-under-MEDIA system check (`sessions_app.E001`) | `sessions_app/collaboration/storage.py` (new) |
| clamd client, server-side MIME sniffing, one-pass length+SHA-256+scan pipeline | `sessions_app/collaboration/scanning.py` (new) |
| Durable offer/start/upload-parts/put-part/complete/download/receipt/cancel, scan verdicts, purge, sweep | `sessions_app/collaboration/transfers.py` (every row write still lives here) |
| Routes | `transfer_views.py`, `sessions_app/urls.py` — `upload-parts/`, `upload-complete/`, `download/`, `parts/<n>/` |
| Celery: scan, purge, 5-minute sweep (beat) | `sessions_app/durable_tasks.py`, re-exported from `tasks.py`; beat entry in `settings_base.py` |
| nginx internal hand-off for local downloads | `nginx/default.conf` `/internal-transfers/` |
| Contract | `api-contracts.md` §"Durable routes as built" (+ the local `PUT parts/{n}/` row) |

### The rules worth keeping

- **Consent before bytes.** No storage object exists until the recipient has
  accepted and the sender has started; the part URLs come from `upload-parts`,
  which refuses anything not `uploading`.
- **The server hashes the bytes itself.** The sender's SHA-256 and every ETag
  are untrusted. `scanning.process` streams the stored object **once**, and
  that one stream feeds the length counter, the SHA-256 and clamd at the same
  time. A byte past the declared size aborts the read.
- **Excess aborts.** A part longer than its slot (local: the read stops one
  byte past it; S3: `ListParts` sizes) or a part number past the end ends the
  transfer `failed`. A missing part or a stale ETag does not — the sender can
  still put that right.
- **Fail closed, every way.** Malware, archive-limit hits, encrypted archives
  (clamd reports these as `FOUND` with `AlertExceedsMax`/`AlertEncrypted`),
  a clamd `ERROR`, a wrong length or digest: `failed`, object deleted.
  Unreachable/slow scanner: stays `scanning`, attempt counted, retried by the
  sweep, `failed`/`scan_unavailable` after 12 attempts. Anything unexpected
  (incl. Celery's soft time limit) also counts an attempt, so nothing loops
  forever. **No path reaches `ready` without a clean verdict.**
- **Download is checked on every request:** recipient only, in the account
  context and profile recorded at acceptance; state `ready`/`received`; scan
  clean; object stored; unexpired. Not the sender, not staff, not the same
  person in another profile. Always an attachment, `nosniff`,
  `CSP: sandbox`; only a short allowlist of *server-detected* types is echoed.
- **Quota is reserved before any URL** (full declared size, under a lock on
  the sender's row) and **released only after deletion is confirmed** — a
  failed delete keeps holding it until the sweep succeeds.
- **Durable outlives the room** once uploaded; an upload fails when the
  sender's binding goes; before start, either side leaving ends it.
- **Object keys are 64 random hex characters**, never a name or the transfer
  id. Audit events carry size and mode, never the file name; a malware log
  line carries the signature name only.

## 3. Results

| Check | Result |
| --- | --- |
| `sessions_app.tests_durable_transfers` (new) | **59 OK** |
| `sessions_app.tests_durable_storage` (new) | **19 OK** |
| `sessions_app.tests_private_transfers` + `tests_collaboration_cors` (RC-017/018, unchanged) | **63 OK** |
| `makemigrations --check` | No changes detected |
| `manage.py check` | no issues |
| Regression: `sessions_app global_settings config livestream` | **981 run: 6 fail, all pre-existing** (§3.1) |

How the tests are real rather than mirrors: storage is the real local backend
in a temp dir; the scanner is the real `ClamdScanner` talking INSTREAM over a
real TCP socket to `FakeClamd`, which frames and answers like clamd (`OK`,
`… FOUND`, `… ERROR`, size limit, silence, refused connection). The archive
bomb is a real 4 MiB-of-zeros zip (< 10 KiB on the wire); the encrypted
archive is a real zip with the encryption flag set in both headers. Every
assertion goes through HTTP with CSRF, Origin and Idempotency-Key. The S3
backend runs against an in-memory fake with S3's shapes and error codes, and
its URLs are presigned by **real botocore** (pure computation), so the tests
read the actual query string a browser would get (`X-Amz-Expires=300` for a
part, `60` for a download, `response-content-disposition=attachment…`).

Command: `.venv/bin/python manage.py test sessions_app.tests_durable_transfers
sessions_app.tests_durable_storage --settings=config.settings_test`

### 3.1 Regression

`manage.py test sessions_app global_settings config livestream
--settings=config.settings_test`: **981 tests, 5 failures + 1 error, 6
skipped.** All six are in `sessions_app.tests` (the old private-session
request/lifecycle suite) and **fail identically on `b8f46681`, the commit
before RC-019** (79 tests there, same 5 + 1, same names). They are
environmental — no LiveKit credentials or Redis locally, matching the
baseline recorded in CLAUDE.md. RC-019 added no failure.

## 4. Not done — and not claimed

- **No browser UI.** The send panel still offers realtime only; nothing in the
  three web apps calls the durable routes. The routes are complete for a
  client to be built against.
- **Never run against a real clamd.** Archive unpacking and limits are
  clamd's; `FakeClamd` models only its replies. Before enabling: run clamd
  with the config below and repeat the EICAR / zip-bomb / encrypted-zip cases.
- **Never run against a real bucket.** The S3 backend is tested against a
  fake client. Before enabling `s3`: one real round trip, plus the bucket
  config below.
- **SQLite only.** The quota lock (`select_for_update` on the sender's row) is
  a no-op on SQLite; the concurrency the contract asks to be proven on
  PostgreSQL (two starts racing for the last of the quota) is not proven here.
- **Prod's real nginx** is not `nginx/default.conf`. The local backend needs
  an equivalent `internal` `/internal-transfers/` location on the box, aliased
  to `COLLAB_DURABLE_ROOT`, and `client_max_body_size` ≥ 9 MiB on the API
  vhost (8 MiB parts).

## 5. To switch it on, later

> **Owner, 2026-12-09: ClamAV installed-not-running, 10 MB for now.** The
> step-by-step to-do is `../SCANNER-TODO.md`; the installer is
> `scripts/operations/clamav.sh` (`install` / `status` / `enable`).

> **Storage decided 2026-12-09: `local`** (owner: "do the free one"). It is now
> the default; S3 stays in the code for later. Bunny was considered and
> rejected *not on cost* (the account is already paid for): the `shiksha` zone
> is public and shared dev/prod; Bunny's S3 API is closed preview and reportedly
> returns no `ETag` on PUT, which the part upload needs; and its native API has
> only a master key, so every byte would pass through Django twice.
> On a box: the folder is `<repo>/private_transfers` (gitignored, created 700);
> docker-compose mounts it into backend, celery and (read-only) nginx at
> `/private_transfers`, which matches the nginx alias. A host-run gunicorn
> needs `COLLAB_DURABLE_ROOT` = the directory nginx aliases.

1. **Scanner.** A clamd reachable from the app box. `clamd.conf`:
   `StreamMaxLength 110M` (≥ max file), `AlertExceedsMax yes`,
   `AlertEncrypted yes`, `MaxScanSize`/`MaxFileSize`/`MaxRecursion`/`MaxFiles`
   at sane values, freshclam running. Set `COLLAB_CLAMD_ADDRESS`
   (`unix:///run/clamav/clamd.ctl` or `tcp://<private-ip>:3310`). Check with
   `scanning.get_scanner().ping()`.
2. **Storage**, one of:
   - `local`: `COLLAB_DURABLE_STORAGE=local`, `COLLAB_DURABLE_ROOT` on a
     persistent volume outside `MEDIA_ROOT` (the system check enforces it),
     owned by the app user, mode 700; the nginx `/internal-transfers/` block
     from `nginx/default.conf` **as it now stands** (it re-adds the headers
     nginx drops behind `X-Accel-Redirect`).
   - `s3`: a **private** bucket per environment (never shared dev/prod);
     `COLLAB_DURABLE_S3_{BUCKET,ENDPOINT_URL,REGION,ACCESS_KEY_ID,SECRET_ACCESS_KEY}`;
     bucket CORS allowing `PUT` from the app origins and exposing `ETag` —
     **apply it with `manage.py durable_bucket_cors --apply`** and confirm the
     plain command then reads `OK` (without `ExposeHeaders: ETag` every upload
     fails at its first part; see `rc019-real-infra.md`);
     a lifecycle rule `AbortIncompleteMultipartUpload` after 1 day. No CDN.
3. Celery worker + beat running (the sweep is the safety net for every
   deadline). Then `collaboration_durable_transfers_enabled = True`.
4. ~~Build the browser half~~ — done (`rc019-durable-ui.md`). Proven against
   real PostgreSQL, a real S3 API, real nginx and a real clamd in
   `rc019-real-infra.md`.

## 6. Rollback

Flag off stops new durable offers and starts; routes stay for in-flight rows
(cancel still works, the sweep still cleans up). Migrations are additive
(new nullable/defaulted columns, three new state values, one index, one
partial unique constraint); reversing them is safe once no row is `uploading`,
`scanning` or `ready`.
