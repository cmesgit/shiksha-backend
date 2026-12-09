# TO DO LATER — switch on the virus scanner (large files over 10 MB)

**Decided by the owner, 2026-12-09:** install ClamAV now, do not run it yet,
and keep files at **10 MB for now**.

## What is true until this is done

- Files up to 10 MB go browser-to-browser over the room's LiveKit connection
  (RC-017/018). Nothing is stored on the server and nothing is scanned; risky
  types (`.exe` etc.) are warned about, not blocked.
- Files over 10 MB are refused **at once**, before the browser reads them
  ("Files can be at most 10 MB for now."). The room snapshot's
  `transfer_limits.large_files` is `false`, and the server refuses a durable
  offer anyway (`durable_enabled()` needs storage + scanner + flag).
- Storage is decided: **local disk** (`COLLAB_DURABLE_STORAGE=local`, the
  default; folder `private_transfers/`, gitignored, created 700).

## Why it is not on yet

clamd needs about **1.2 GB of RAM** (≈2.4 GB during a signature reload unless
`ConcurrentDatabaseReload no`, which the script sets). Prod had ≈0.5 GB free
(2026-12-09). ClamAV itself is free; the only cost is the memory.

## Steps, when ready

1. **Pick where it runs.** Recommended: a small separate box (~2 GB RAM, ~$12/mo
   on DigitalOcean at the time of writing — check), reachable from the app
   boxes over the PRIVATE network only. Dev and prod can share it. Or more RAM
   on the app box.
2. **Install** (if not already — it may have been done ahead of time):
   `sudo scripts/operations/clamav.sh install` — installs and configures,
   starts nothing (services masked). `… status` shows the state.
3. **Start it:** `sudo scripts/operations/clamav.sh enable` (same box) or
   `… enable --listen <private-ip>` (separate box). It refuses to start with
   under 1.5 GB available. It prints the `COLLAB_CLAMD_ADDRESS` to use.
4. **On each app box:** set `COLLAB_CLAMD_ADDRESS`; make sure
   `COLLAB_DURABLE_ROOT` is the directory nginx's `/internal-transfers/`
   aliases (docker-compose already mounts `./private_transfers` for backend,
   celery and nginx); the Celery worker **and beat** must run (the sweep is the
   safety net for every deadline). Restart the app. Check:
   `python manage.py shell -c "from sessions_app.collaboration import scanning; print(scanning.get_scanner().ping())"` → `True`.
5. **Admin settings:** turn on `collaboration_durable_transfers_enabled`.
   The Files panel then reads "Up to 10 MB goes instantly. Larger files, up to
   100 MB, are uploaded and checked for viruses first."
6. **Prove it on that box:** send a clean 15 MB file (arrives) and a file with
   the EICAR test string (blocked, "the virus check found a threat").

## Not covered by this note

- The whole Astra feature lives on `docs/shiksha-remote-plan-on-dev` (backend)
  and `feat/rc019-durable-ui` / `rc019/durable-ui` (web apps, shared) — **not
  merged or deployed anywhere**. Shipping it is a separate decision.
- Evidence for everything above: `evidence/rc019-durable-transfers.md`
  (§5 switch-on), `evidence/rc019-real-infra.md` (real clamd/nginx/PG/S3).
