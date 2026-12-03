# Y2Y Spatial Library — Deployment & Operating Notes

Operator-facing guidance: where the pieces live, and the rules that
keep the catalogue safe. Design rationale is in `DESIGN.md`; command
detail in `COMMAND_REFERENCE.md`.

---

## Code vs. data — two different things

| Thing | Lives in | Distributed via | In git? |
| ----- | -------- | --------------- | ------- |
| **Code** (`pipeline/`, tests, docs) | GitHub | GitHub Release (`scripts/update_windows.ps1`) | ✅ yes |
| **Data** (`library/**`, `inventory/inventory.db`, `queue/**`) | one operating machine | not distributed via git | ❌ no (see `.gitignore`) |
| **Catalogue view** (`inventory/inventory.xlsx`) | regenerated from the DB | read-only mirror (SharePoint, etc.) | ❌ no |
| **Published layers** | ArcGIS Online | the Conservation Atlas | n/a |

The data is **deliberately not in git** — geospatial binaries don't
belong there, and the catalogue is a live SQLite database, not a
versionable text file. GitHub carries code; the data is a separate,
single-source-of-truth working copy.

**Access model:**
- A **single steward** adds/edits the catalogue (runs the pipeline).
- Everyone else consumes published layers via **AGOL**.
- The read-only `inventory.xlsx` (and optionally the `library/` files)
  can be **mirrored** to a shared drive for browse/copy access.

---

## The one hard rule: never let a file-sync service touch the *live* DB

`inventory/inventory.db` runs in **WAL mode** — during a write it has
`-wal` and `-shm` sidecar files that must stay consistent *as a set*.
Dropbox / OneDrive / SharePoint sync clients know nothing about SQLite
transactions. If one uploads the `.db` mid-write (or without its matching
`-wal`), the result is a **corrupted catalogue** or a `… (conflicted
copy).db`.

Single-writer reduces this but does **not** eliminate it — a sync firing
during a `y2y` write is enough.

### Operating rules

1. **Pause sync (Dropbox/OneDrive) while running any `y2y` command.**
   Resume only *after* the command fully finishes. This closes the one
   real danger window. Simplest fix, no setup.

2. **One operating machine, period.** Never open/edit the catalogue from
   a second machine that also syncs the same folder. That's the
   conflicted-copy / corruption path that pausing doesn't protect against.

3. **Sync is not backup.** A bad ingest or fat-finger should be
   recoverable independent of sync, so every `y2y reconcile` (the
   weekly check) saves a dated copy of `inventory.db` to `backups/`
   inside the software folder, which is outside the synced folder
   (`C:\Y2Y\y2y-spatial-library\backups` on the operator's machine).
   The newest 8 weekly copies are kept (copies made before a migration
   are never deleted). It is automatic; the steward does
   nothing. The folder is gitignored, so the catalogue never reaches
   git and the update scripts are not affected by it.

   To restore: pause sync, copy the chosen `inventory_<timestamp>.db`
   over `inventory/inventory.db`, then run `y2y export-xlsx` and
   `y2y reconcile --deep`. These copies sit on the same disk as the
   code, so they cover mistakes and sync problems, not a lost or
   failed computer.

### Set-and-forget alternative (macOS + Dropbox only)

This does not apply to the steward's Windows + OneDrive setup, where
pausing sync (rule 1) is the method. Instead of pausing each session, tell Dropbox to ignore the DB files so
it never syncs them:

```bash
cd <project-root>
xattr -w com.dropbox.ignored 1 inventory/inventory.db
xattr -w com.dropbox.ignored 1 inventory/inventory.db-wal 2>/dev/null
xattr -w com.dropbox.ignored 1 inventory/inventory.db-shm 2>/dev/null
```

Ignored = not synced and not backed up by Dropbox — which is fine
architecturally (the `.db` is the steward's source of truth; others read
`inventory.xlsx`, which keeps syncing) — **provided** you have a separate
backup per rule 3.

### Health check

Confirm the catalogue is intact any time:

```powershell
# Windows, with the venv activated and OneDrive sync paused
python -c "import os, sqlite3; print(sqlite3.connect(os.path.join(os.environ['Y2Y_ROOT'], 'inventory', 'inventory.db')).execute('PRAGMA integrity_check').fetchone()[0])"
# expect: ok
```
```bash
# macOS / Linux, from the data root
source .venv/bin/activate
python -c "import sqlite3; print(sqlite3.connect('inventory/inventory.db').execute('PRAGMA integrity_check').fetchone()[0])"
# expect: ok
```

Also watch for `*conflicted copy*` / `*-conflict*` files appearing in the
tree — their presence means a sync divergence happened and needs manual
resolution before the next run.

---

## Recommended layouts

**A — Working copy local, shared drive is a published mirror (safest).**
The live tree (`library/`, `inventory/`, `queue/`) lives on a local path
*outside* the synced folder; the pipeline runs there with zero sync risk.
After a session, copy `library/` + `inventory.xlsx` to the shared drive
for the read/copy crowd.

**B — Work in the synced folder, pause sync during runs (pragmatic).**
This is the steward's setup: the code and `.venv` are on a local path
(`C:\Y2Y\y2y-spatial-library`) and the data root is in the
OneDrive-synced SharePoint folder, selected with `Y2Y_ROOT`.
The data tree sits in the Dropbox/OneDrive/SharePoint folder so files are
"internal" automatically; the steward pauses sync during `y2y` commands
(rules above). This is what most teams actually do; acceptable with a
disciplined single steward and infrequent edits.

Either way: the `library/` files and `inventory.xlsx` are safe to mirror;
the **live `inventory.db` is the only thing that must not be synced
mid-write**.

---

## Releases and versions

- The version is set in one place, `pipeline/__init__.py`. `y2y --version`
  prints it.
- Every change the operator should receive is a release: bump the version, add
  an entry to `CHANGELOG.md`, merge to `main`, and tag the merge `vX.Y.Z`.
- `main` may run ahead of the latest release. Pull requests can be merged to
  `main` at any time; nothing reaches the operator until a release is tagged.
- The operator installs releases only. `scripts/setup_windows.ps1` (first
  install) and `scripts/update_windows.ps1` (updates) fetch the tags and check
  out the newest `vX.Y.Z`, so the code folder sits on a detached HEAD at that
  tag. The operator does not use `git pull`.
- A release is a tag named exactly `vX.Y.Z`, created with GitHub Releases. The
  scripts pick the highest version number, so do not push a `vX.Y.Z` tag for
  code the operator should not get.
- `0.9.x` is the pilot on the steward's machine. `1.0.0` is reserved for the
  February 2027 launch to Y2Y staff.
- To go back to an earlier release:
  `scripts/update_windows.ps1 -Version vX.Y.Z`.
- Catalogue migrations are automatic. `scripts/update_windows.ps1` runs
  `y2y migrate` after installing a release, and every `y2y` command checks the
  catalogue when it starts. Pending migrations are applied in order after the
  catalogue is copied to the `backups` folder in the software folder. No one
  runs a migration script by hand.
- Going back to an earlier release does not undo a migration. If the catalogue
  is newer than the code, `y2y` refuses to run and says so. To really go back,
  restore the matching `pre-migration` copy from `backups` over
  `inventory.db` (OneDrive paused), then install the older release.

---

## Handing the steward role to an internal operator

A new operator who starts with an empty library (the November 2026
Windows deployment) needs no data transfer: follow
`ONBOARDING_WINDOWS.md`, which creates an empty data root.

To hand over an **existing** library, a handoff needs a **one-time data
transfer** (zip / drive / shared-folder grant) in addition to the code,
because the data isn't in git. Checklist:

1. **Code** — `git clone` the repo; on Windows run
   `scripts\setup_windows.ps1` (installs the latest release), elsewhere `pip install -e .` into a fresh venv.
2. **Data** — one-time copy of `library/` + `inventory/inventory.db` to
   the operator's machine.
3. **AGOL** — their own `Y2Y_AGOL_CLIENT_ID` + `y2y agol-sync login`.
4. **Docs** — point them at `CHEATSHEET.html` and this file.
5. **Confirm** — `y2y reconcile --deep` (catalogue ↔ files 1:1) and
   `y2y agol-sync status` (AGOL link intact).

After handoff, code flows via GitHub; the data working copy lives with the
operator; the contractor maintains code only.
