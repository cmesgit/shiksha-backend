# Getting the canonical `shared/` tree onto another machine

Written 2026-12-04. Context: `STATE-2026-12-01.md`'s "Two `shared/` trees" section.
The local `shared/` tree (`~/workspace/projects/work/shared/`, no remote of its
own) is authoritative — it has RC-015 and the salvaged RC-011 tests, the
GitHub `cmesgit/shared` repo does not. The two trees have **no common
ancestor** (`git merge-base` → nothing), so a normal `pull`/`push` between them
is refused; forcing it needs `--allow-unrelated-histories` or a force-push,
and either clobbers real work. See that section before changing anything here.

## What's been done

The authoritative local tree (commit `f7ec60d`) is pushed to `cmesgit/shared`
as a **new branch**, `astra-shared-canonical` — `main` and
`rc011/assistance-consent-ui` on that repo are untouched.

## Update 2026-12-05: the canonical branch now has the fixes

`astra-shared-canonical` is at `1212576` (fast-forwarded from `f7ec60d`; no force,
`main` untouched). It now also contains:

* the five fixes found by driving RC-015 in a real browser (`c5e6297`; see
  `BROWSER-DRIVE-2026-12-04.md`), already copied into `shiksha-frontend`,
  `shiksha-teacher-dashboard` and `shiksha-student-dashboard`;
* a safer `sync.mjs` (skips an app that is not checked out, never creates an app
  folder, compares modulo CRLF/LF); and
* a **"Working across machines"** section in that repo's `README.md` with the layout,
  first-time clone, how to pull a change and how to make one.

**The original laptop** (`~/workspace/projects/work/shared/`, no remote) can simply
adopt it, because `f7ec60d` is *that tree's own commit* and the new commits sit on top:

```bash
cd ~/workspace/projects/work/shared
git status                      # must be clean; commit or stash local work first
git remote add origin https://github.com/cmesgit/shared.git
git fetch origin
git merge --ff-only origin/astra-shared-canonical   # refuses if histories diverged
node sync.mjs --check           # from the workspace: node shared/sync.mjs --check
```

If `--ff-only` refuses, the laptop has local commits the canonical branch lacks:
stop and reconcile, do not force.

**Any other machine**: clone it **as `shared`, next to the apps** (each app's
`sync:shared` runs `node ../shared/sync.mjs`):

```bash
cd <workspace>
git clone --branch astra-shared-canonical https://github.com/cmesgit/shared.git shared
node shared/sync.mjs --check
```

The repo's default branch is still `main`, the older unrelated tree, so a plain
`git clone` without `--branch` gets the wrong one. Changing the default branch is a
separate decision and has not been made.

## One prompt for the other machine

Run this there. It does **not** touch that machine's existing `shared/` — it
clones into a separate directory first, because that machine's own `shared/`
is likely its own local-only tree (same situation this one started in) and may
carry work the canonical tree doesn't have yet.

```bash
gh auth setup-git   # only if not already authenticated as the cmesgit account
git clone --branch astra-shared-canonical https://github.com/cmesgit/shared.git shared-canonical-check
diff -rq shared-canonical-check/ ~/workspace/projects/work/shared/
```

Read the diff before replacing anything. If the existing local `shared/` has
nothing the canonical tree lacks, swap it in; if it has local-only work,
reconcile that first — don't just overwrite.

## Still outstanding

`ControlRequestDialog.test.jsx` (245 lines, from `cmesgit/shared`'s `main`)
is not in the canonical tree yet. It needs `@testing-library/react` installed
in `shiksha-teacher-dashboard` first (`npm i -D @testing-library/react`), then
restore the file and run it. Once that lands, `cmesgit/shared`'s old `main`
holds nothing the canonical tree lacks and can be archived.
