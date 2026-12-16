# Y2Y Spatial Library — Full Command Reference

Exhaustive reference for the `y2y` CLI: every command, every option,
behaviour notes, and lookup tables. For a quick everyday subset see
`CHEATSHEET.md`; for design rationale see `DESIGN.md`; for narrative
how-to see `README.md`.

**Contents**

1. [Environment & invocation](#1-environment--invocation)
2. [Ingest](#2-ingest)
3. [Lifecycle: update / rename / refresh / snooze / tombstone](#3-lifecycle)
4. [Reconcile (the weekly check)](#4-reconcile-the-weekly-check)
5. [Export](#5-export)
6. [AGOL setup: login / init-categories](#6-agol-setup)
7. [AGOL: status](#7-agol-status)
8. [AGOL: push](#8-agol-push)
9. [AGOL: the weekly sync and group audit](#9-agol-the-weekly-sync-and-group-audit)
10. [AGOL: pull](#10-agol-pull)
11. [AGOL: adopt](#11-agol-adopt)
12. [AGOL: usage and unpublish](#12-agol-usage-and-unpublish)
13. [Vector Tile Layer workflow](#13-vector-tile-layer-workflow)
14. [Reference tables](#14-reference-tables)
15. [Workflows / recipes](#15-workflows--recipes)

---

## 1. Environment & invocation

```powershell
# Windows (the steward's machine): activate, then pause OneDrive sync
C:\Y2Y\y2y-spatial-library\.venv\Scripts\Activate.ps1
```

Examples in this document are written for Windows PowerShell. On macOS or
Linux, activate with `source .venv/bin/activate`, open files with `open`
instead of `start`, and set variables with `export NAME=value` instead of
`$env:NAME = "value"`.

```
y2y [--root DIRECTORY] COMMAND [ARGS]...
```

- `--root DIRECTORY` — the data root. If it is not given, the `Y2Y_ROOT`
  environment variable is used, and if that is not set, the current
  working directory. All paths (`queue/`, `library/`, `inventory/`,
  `reports/`) resolve under it.
- `DATASET_ID` — every dataset has an ID like `ds_01ABC…`. Look it up in
  the `dataset_id` column of `inventory/inventory.xlsx`.
- `y2y --help` — list all commands.
- `y2y --version` — print the installed version (see `CHANGELOG.md`).
- `y2y <command> --help` — full options for any command.

**Source of truth:** `inventory/inventory.db` (SQLite). `inventory.xlsx`
is a rendered view of it, edited only through `y2y apply-edits` (§3). AGOL is a downstream publication target;
catalogue mutations never block on it.

**Common option — `--actor NAME`:** every mutating command accepts it to
record who made the change in the changelog. Defaults to `$USER`, your
login name on the machine (`USERNAME` on Windows).

---

## 2. Ingest

```
y2y ingest [--approve] [--actor TEXT]
```

Two phases of one command:

- **Phase 1 (default, no flag) — scan.** Walks `queue/incoming/`,
  inspects each file, and stages accepted source datasets into the
  review sheet, `pending.xlsx`, for review. The sheet is kept in the
  software folder (`C:\Y2Y\y2y-spatial-library\pending\pending.xlsx`),
  not in the synced data folder, because Excel cannot save a
  OneDrive-synced workbook that `y2y` rewrites. The staged source files
  stay in `queue/processing/`. A sheet left in `queue/processing/` by
  0.9.3 or earlier is carried over on the next `y2y ingest`. Rejected files go to
  `queue/rejected/` with a `.rejected.yaml` sidecar explaining why.
  `.vtpk` files are dispatched to VTPK-ingest handling (filed into
  `library/vtpk/`, matched to a catalogue row by file stem). A GPKG and
  its same-stem `.vtpk` dropped together are auto-paired.
- **Phase 2 (`--approve`) — promote.** Validates every `ready=TRUE` row
  in `pending.xlsx` (transform → canonical validation → intrinsic
  snapshot), moves the file into `library/spatial/<category>/…`, inserts
  the catalogue row, archives the source bundle to `queue/archived/`,
  and (if logged in) publishes the new row to AGOL straight away. The
  command does not print the result of that publish; check it with
  `y2y agol-sync status` (`clean` = published).

| Option      | Description |
| ----------- | ----------- |
| `--approve` | Run Phase 2 instead of Phase 1. |
| `--actor`   | Changelog actor at promotion. Defaults to `$USER`. |

**Review-sheet fields** you fill before approve: `title`, `summary`,
`description`, `category`, `subcategory` (Species only), `tags`,
`terms_of_use`, `acknowledgements`, `data_steward`, `agol_format`,
`authoritative`, `update_frequency`, and `ready` (set to `TRUE`).
`agol_format` is pre-filled from the format, `authoritative` is pre-filled
`yes` and `update_frequency` is pre-filled `NA`. `category` is
guessed from the file name and is often empty. `target_filename` and
`status` are pre-filled. For a raster, also fill `classification`
(`continuous` or `categorical`). Optional: `temporal_start`,
`temporal_end`, `notes`. The grey `source_size_mb` column shows the size
of the source file, to help choose `agol_format` (see
[`agol_format` values](#agol_format-values)); it appears in the review
sheet only.

**Header colours** (also in the sheet's `legend` tab). Columns are laid out
in this order, with `_validation_error` right after `ready`:

| Colour | Meaning |
| ------ | ------- |
| Yellow | `ready`, the control column. |
| Blue | You fill it; it is published to ArcGIS Online. Lighter blue = optional. |
| Orange | You fill it; it stays in the catalogue. Lighter orange = optional. |
| Grey | Filled by the pipeline. Do not edit. |
| Mauve | Written by the ArcGIS Online sync (`agol_item_id`). Do not edit. |
| Red | `_validation_error`, the pipeline's error message. |

**Field rules**

- `category`: exactly one of `Boundaries, Tenure & Governance`, `Biodiversity & Ecosystems`, `Climate Change`, `Connectivity & Wildlife Movement`, `Species`, `Water`, `Land Cover, Land Use & Disturbance`, `Human Dimensions of Conservation`, `Threats & Infrastructure`, `Demographics & Socioeconomic Data`. For `Species` only, `subcategory`
  is one of `Caribou`, `Elk`, `Goat`, `Grizzly Bear`, `Multi-Species`,
  `Wolverine`, `Other`.
- `tags`: separate tags with `;` (a `,` also works). The cell cannot be
  empty. Enter `NA` (any letter case) on its own if the dataset should
  have no tags; `NA` is never published as a tag and cannot be mixed
  with real tags.
- `authoritative`: `yes` or `no`. `yes` gives the ArcGIS Online item the
  "Authoritative" badge at push; `no` removes it.
- `temporal_start` / `temporal_end`: the period the data covers, as
  `YYYY`, `YYYY-MM` or `YYYY-MM-DD`. Leave empty if it does not apply.
- `update_frequency`: how often the dataset is expected to be updated:
  `quarterly`, `biannually` or `annually`. The cell cannot be empty.
  Leave the pre-filled `NA` (any letter case) if no updates are expected.
  Reviews come up on fixed dates, listed under `y2y reconcile` (§4).
- `agol_item_id`: leave empty. It is filled in when the dataset is
  published.

**On validation failure:** the row's `ready` flips back to `FALSE` and
`_validation_error` explains the problem. Fix the underlying issue, set
`ready=TRUE`, re-run `y2y ingest --approve`.

**Leftover rows:** if an older copy of `pending.xlsx` comes back (Excel or
OneDrive merged copies), rows that were already approved are removed from the
sheet and the command says how many. Nothing else is needed.

**Typical flow**
```powershell
# drop files into queue\incoming\
y2y ingest
start C:\Y2Y\y2y-spatial-library\pending\pending.xlsx  # edit + set ready=TRUE, close Excel
y2y ingest --approve
```

### External layers: `external_layers.txt`

```
queue\incoming\external_layers.txt     (one service address per line)
y2y ingest
```

There is no command that takes an address. Like every other ingestion,
an external layer goes in through the ingestion folder.

This adds a layer that **another organisation hosts** (for example a
provincial government map service) as an *external reference layer*.
The data is not downloaded: it stays on the provider's server and keeps
streaming from there, so it uses no ArcGIS Online storage credits. What
Y2Y gets is its own catalogue row and its own ArcGIS Online item, with
our title, tags, category, summary and terms of use, which we cannot set
on the provider's item.

Save a text file named `external_layers.txt` in `queue\incoming\` with
one service address per line (blank lines and lines starting with `#`
are ignored), then run `y2y ingest` as usual. An address that was added
is removed from the file; one that could not be added (wrong address,
service not answering, already in the catalogue) stays in the file and
is listed with the reason. When no address is left the file is deleted.

An address is the public address of an ArcGIS service. It must start
with `https://` and end in `FeatureServer`, `MapServer`, `ImageServer`
or `VectorTileServer`, optionally followed by a layer number
(`.../MapServer/8`). You find it on the provider's ArcGIS Online item
page under "URL". Services that need a login are refused.

**WMS and WFS links from the BC Data Catalogue.** A dataset's page there
gives a WMS link (`https://openmaps.gov.bc.ca/geo/pub/<LAYER>/ows?service=WMS...`),
not an ArcGIS address. You can paste that link as it is. `y2y ingest`
looks up the same layer in BC's ArcGIS services and uses that address;
the `source_url` column shows it, and `notes` is pre-filled with a
sentence saying it was found from your link. If no ArcGIS address
exists for the layer, the link stays in the file and the reason is
printed. A WMS layer itself is never published, and WFS links are not
supported yet. WMS and WFS links from other providers are refused: find
the layer's ArcGIS address instead.

For each address, `y2y ingest` reads the service's public description
and adds one row to `pending.xlsx` with `agol_format` = `external-layer`
and the address in `source_url`. `title`, `description` and
`acknowledgements` are pre-filled from the service where it provides
them. Nothing is written to the catalogue yet.

Then review and approve as for a file:

- Fill `summary`, `tags`, `terms_of_use` (the provider's licence),
  `category`, `data_steward`, and check the pre-filled fields.
  `update_frequency`, `temporal_start` / `temporal_end` and `notes` work
  exactly as for a file dataset.
- `authoritative` is pre-filled `yes`, as for every dataset: the layer
  comes straight from the provider's own service. Set `no` if it should
  not carry the "Authoritative" badge.
- Leave `target_filename`, `agol_format` and `source_url` as they are.
- Set `ready` to `TRUE` and run `y2y ingest --approve`.

Approve writes the catalogue row (no library file) and, if logged in,
creates the Y2Y-owned item on ArcGIS Online in the category's folder,
shared to the organisation and the Conservation Atlas group. If the
provider's own item is also in the group, remove it from the group by
hand so staff see one copy; the weekly reconcile report points it out.

Afterwards an external layer behaves like any other dataset: the same
fields, the same `y2y update`, the same metadata on ArcGIS Online
(title, summary, description, tags, terms of use, credits, category,
"Authoritative" badge), the same update reminders and `y2y snooze`, and
the same rules when it is deprecated or tombstoned. Only what depends on
a library file is different:

- `y2y update <id> --set category=...` (and `subcategory`, `source_url`)
  works for external layers, since there is no file to move.
  `y2y rename` does not apply.
- `y2y refresh <id>` has no file to re-read. Run it once you have looked
  at the provider's layer: it checks that the service still answers and,
  if the layer was due for an update, moves the due date to the next
  review date.
- The layer keeps the provider's style. `y2y agol-sync restyle` does not
  apply, and the item gets no generated thumbnail.
- `y2y reconcile` checks that the provider's service still
  answers and lists the ones that do not.
- Deprecating or tombstoning follows the usual rules, and only ever
  removes Y2Y's item. The provider's service and item are never touched.

```powershell
# external_layers.txt holds, for example:
#   https://maps.gov.bc.ca/arcgis/rest/services/whse/bcgw_pub_whse_wildlife_inventory/MapServer/8
notepad "$env:Y2Y_ROOT\queue\incoming\external_layers.txt"
y2y ingest
start C:\Y2Y\y2y-spatial-library\pending\pending.xlsx  # fill the row, set ready=TRUE, close Excel
y2y ingest --approve
```

---

## 3. Lifecycle

### `y2y update`

```
y2y update [--set KEY=VALUE]... [--actor TEXT] [--yes] DATASET_ID
```

Update non-locked metadata fields. Repeat `--set` per field.

| Option    | Description |
| --------- | ----------- |
| `--set`   | Field to update, as `KEY=VALUE`. Repeatable. |
| `--actor` | Changelog actor. Defaults to `$USER`. |
| `--yes`   | Skip the confirmation asked before deprecating a dataset that is published on AGOL. |

**Updatable fields:** `title`, `status` (`active` / `deprecated`),
`classification` (raster only), `data_steward`, `summary`,
`description`, `tags` (`;`-delimited, or `NA` for none), `terms_of_use`,
`acknowledgements`, `agol_item_id`, `internal_notes`, `agol_format`,
`authoritative` (`yes` / `no`), `temporal_start`, `temporal_end`
(`YYYY`, `YYYY-MM` or `YYYY-MM-DD`; empty clears), `update_frequency`
(`NA`, `quarterly`, `biannually` or `annually`). `agol_item_id` is
normally filled by the push; set it by hand only before
`y2y agol-sync adopt`.

Rejected: locked columns (`checksum_sha256`, `size_bytes`, `mtime`,
`library_crs`, `geographic_extent_bbox` — only `refresh` changes these) and
movement-bound columns (`file_path`, `category`, `subcategory` — use
`rename`). `status='tombstoned'` is rejected here — use `tombstone`.

**Update schedule.** Changing `update_frequency` puts the dataset on
that frequency's next review date (§4); `NA` takes it off the schedule.
The review date itself (`next_update_due`) is kept by the pipeline and
cannot be set here: use `y2y snooze`. `update_frequency` stays in the
catalogue, so changing only it does not push anything to AGOL.

**Deprecating takes the layer off AGOL, unless it is still in use.**
`--set status=deprecated` on a published dataset warns you, asks for
confirmation, then checks whether the layer is used: in a web map in
the organisation, or requested in the last six months.

- **Not in use:** its AGOL item(s) are permanently deleted. Styling
  saved on the layer is lost.
- **In use:** the layer stays on AGOL with the **Deprecated** badge,
  and comes up in the reconcile report at the next removal review
  (1 April or 1 October) for you to delete or snooze. See
  `y2y agol-sync usage` for what uses it.

The library file and the catalogue row are kept either way. Answering
no changes nothing. If AGOL cannot be reached, the status still changes
and the next `y2y reconcile` does the check. `--set
status=active` publishes the dataset again: as a **new** item if the
layer was deleted, on the same item if it was kept.

```bash
y2y update ds_01ABC --set summary="Revised text"
y2y update ds_01ABC --set tags="caribou;telemetry" --set data_steward="Ethan"
y2y update ds_01ABC --set agol_format=vector-tile-layer
y2y update ds_01ABC --set tags=NA --set authoritative=no
y2y update ds_01ABC --set temporal_start=2020 --set temporal_end=2020
y2y update ds_01ABC --set update_frequency=annually    # review every 1 April
y2y update ds_01ABC --set update_frequency=NA          # no more updates expected
y2y update ds_01ABC --set status=deprecated     # off AGOL, unless still in use
y2y update ds_01ABC --set status=active         # publishes it again (new item)
y2y update ds_01EXT --set category="Species" --set subcategory="Grizzly Bear"   # external layers only
y2y update ds_01EXT --set source_url="https://.../MapServer/8"                  # external layers only
```

For an external layer (`agol_format` = `external-layer`), `category`,
`subcategory` and `source_url` can also be set here. Setting a new
`category` clears the old `subcategory` unless you give one. A new
`source_url` must be the same kind of service as the old one.
`agol_format` cannot be changed to or from `external-layer`.

### `y2y apply-edits`

```
y2y apply-edits [--dry-run] [--yes] [--actor TEXT]
```

Bring edits made in `inventory\inventory.xlsx` into the catalogue, for
as many datasets as you like in one go. This is `y2y update` for a whole
sheet: the same fields, the same checks, the same changelog entries, and
the same push to AGOL.

1. Open `inventory\inventory.xlsx` and edit cells in the **blue** and
   **orange** columns. Columns with fixed values (`update_frequency`,
   `status`, `authoritative`, `agol_format`, `classification`) have a
   dropdown. Fill-down works.
2. Save and **close Excel**.
3. Run `y2y apply-edits`. It lists every change (dataset, field, old
   value, new value) and asks `Apply N change(s) to M dataset(s)?`.
   Nothing is written until you answer `y`.

| Option      | Description |
| ----------- | ----------- |
| `--dry-run` | List the changes and stop. |
| `--yes`     | Apply without asking. |
| `--actor`   | Changelog actor. Defaults to `$USER`. |

**What can be edited.** Every blue or orange column that `y2y update`
accepts. A lighter-shade (optional) cell may be emptied; the others may
not. `category` and `subcategory` can be changed for external layers
only (for a file, use `y2y rename`). `source_url` is a grey column: change
it with `y2y update`. Changes to grey or
mauve columns, rows you add, and rows you delete are ignored: datasets
are added with `y2y ingest` and removed with `y2y tombstone`. Sorting
and filtering the sheet is fine; rows are matched by `dataset_id`.

**All or nothing.** If any cell holds a value that is not valid, the
command lists the problems and applies nothing. Fix the cells and run
it again.

**The catalogue stays the source of truth.** The catalogue is backed up
to the `backups` folder before the changes go in, and the sheet is
rewritten from the catalogue afterwards.

- If Excel still has the file open, the command stops and tells you to
  close it.
- While the sheet holds edits that have not been applied, no other
  command overwrites it. It says `inventory.xlsx was not refreshed` and
  the sheet catches up at the next `y2y apply-edits`. To throw the edits
  away instead, run `y2y export-xlsx --discard-edits`.
- If a value changed in the catalogue after the sheet was written (for
  example through `y2y update`) and you edited the same cell, that edit
  is listed as a **conflict** and left out. The newer catalogue value
  is kept; redo the edit in the refreshed sheet if you still want it.

**ArcGIS Online.** Edits to blue columns are pushed to AGOL, as with
`y2y update`. Edits to orange columns are not. Setting `status` to
`deprecated` on a published dataset takes its layer off AGOL unless it
is still in use (see `y2y update`); the command spells this out before
it asks.

```bash
y2y apply-edits --dry-run     # what would change
y2y apply-edits               # list, ask, apply
```

### `y2y rename`

```
y2y rename [--actor TEXT] DATASET_ID NEW_PATH
```

Move a file within `library/` and update `file_path` (+ derived
`category` / `subcategory`). `NEW_PATH` is library-relative using
folder-name conventions and must pass the naming validator.

Handles three filesystem situations: file at old path only (moves it);
file already at new path (records the rename you did manually); file at
both or neither (errors — resolve manually).

```bash
y2y rename ds_01ABC "Water/streams_v2.gpkg"
y2y rename ds_01ABC "Species/Caribou/dens_2024.gpkg"
```

### `y2y refresh`

```
y2y refresh [--actor TEXT] DATASET_ID
```

Re-stat the canonical file after editing it in place (added a field,
recomputed values, rebuilt overviews). Recomputes checksum / size /
mtime / crs / bbox from disk. Refuses if the file no longer passes
canonical validators. No-op when nothing changed.

If the dataset was due for an update (see `y2y snooze`), the refresh
counts as that update and the dataset moves to its next review date.

```bash
y2y refresh ds_01ABC
```

### `y2y snooze`

```
y2y snooze [--until DATE] [--reason TEXT] [--actor TEXT] DATASET_ID
```

Move a dataset's update reminder to its next review date. Use it when
`y2y reconcile` lists a dataset under "Updates due" and there is nothing
new to bring in yet. Only `next_update_due` changes, with a changelog
entry. Nothing is sent to AGOL.

| Option     | Description |
| ---------- | ----------- |
| `--until`  | Snooze to this date (`YYYY-MM-DD`, after today) instead of the next review date. |
| `--reason` | Optional reason recorded in the changelog. |
| `--actor`  | Changelog actor. Defaults to `$USER`. |

Refused for a dataset with no update schedule (`update_frequency` is
`NA`) and for one that is deprecated or tombstoned.

**Deprecated layers kept on AGOL.** The one exception: a deprecated
dataset whose layer was kept on AGOL because it was still in use. When
`y2y reconcile` lists it under "delete or snooze",
`y2y snooze <id>` keeps the layer until the next removal review
(1 April or 1 October). `--until` does not apply there.

```bash
y2y snooze ds_01ABC                          # ask again at the next review date
y2y snooze ds_01ABC --until 2027-06-01 --reason "2026 edition due in May"
```

### `y2y tombstone`

```
y2y tombstone [--reason TEXT] [--actor TEXT] [--yes] DATASET_ID
```

Soft-delete: set `status='tombstoned'` and delete the file from
`library/`. The row stays permanently as an audit record;
`dataset_id` stays reserved. Reconcile thereafter expects the file
absent. Confirmation-prompted unless `--yes`. If the dataset is
published on AGOL, the prompt says so and its AGOL item(s) are
permanently deleted as well; if AGOL cannot be reached, the next
`y2y reconcile` removes them.

| Option     | Description |
| ---------- | ----------- |
| `--reason` | Optional reason recorded in the changelog. |
| `--actor`  | Changelog actor. Defaults to `$USER`. |
| `--yes`    | Skip the confirmation prompt. |

```bash
y2y tombstone ds_01ABC --reason "superseded by 2025 update"
```

**Auto-sync note:** `update` / `rename` / `refresh` on a published row
auto-mark it `pending_push` and attempt a best-effort AGOL push (see §8).
Tombstoning a published row removes its AGOL item(s) instead.
Deprecating one removes them if the layer is not in use, and otherwise
keeps the layer marked Deprecated.

---

## 4. Reconcile (the weekly check)

```
y2y reconcile [--deep] [--fix-renames] [--dry-run] [--local] [--agol] [--actor TEXT]
```

The one weekly command. It runs every check in order and writes ONE
report to `reports/reconcile_<YYYY-MM-DD>.md`. The report opens with a
"Needs your attention" list and the files summary, then shows only what
there is to report: a section that would say "none" is left out. The
steps:

1. **Catalogue backup.** Saves a dated copy of `inventory.db` to the
   `backups` folder inside the software folder
   (`C:\Y2Y\y2y-spatial-library\backups`), before anything changes. The
   folder is outside SharePoint and is never put in git. The newest 8
   copies are kept; older ones are deleted. Nothing to set up.
2. **Files and catalogue.** Compares `library/` with the catalogue
   (findings below).
3. **ArcGIS Online sync.** Removes the layers of retired datasets,
   pushes pending changes, retries errors, and flags layers edited on
   AGOL (§9).
4. **Atlas group audit.** Checks that the Y2Y Conservation Atlas group
   holds exactly what the catalogue published (§9).
5. **Updates due.** Lists the datasets to review (below).

The ArcGIS Online connection is checked first. If it is not working
(not logged in, or AGOL can't be reached), the command stops before
changing anything: no backup, no report. Fix the connection
(`y2y agol-sync login`) and run it again. To run the other checks
without ArcGIS Online on purpose, use `--local`.

| Option          | Description |
| --------------- | ----------- |
| `--deep`        | Recompute SHA-256 for every file (vs stat-only: size + mtime). |
| `--fix-renames` | Prompt to confirm + apply each detected rename. Implies `--deep`. Not with `--dry-run`. |
| `--dry-run`     | Change nothing in the catalogue or on AGOL, and make no backup. The report shows what a normal run would do, including the layers it would remove. |
| `--local`       | Skip the ArcGIS Online steps (3 and 4). The workaround when ArcGIS Online is down. |
| `--agol`        | Run the ArcGIS Online steps on a machine where auto-push is off (`Y2Y_AGOL_AUTO_PUSH=false`). On such a machine they are skipped unless this is given. Not needed on the steward's machine. |
| `--actor`       | Changelog actor when applying fixes. Defaults to `$USER`. |

**File findings:** orphans (file, no row), ghosts (row, no file), drift
(content changed + non-canonical), schema violations, renames
(deep-mode ghost+orphan checksum pairs), auto-resolved drift (content
changed but still canonical — snapshot auto-refreshed), and VTPK
invariants (missing / stale / orphan).

**Updates due (reminder).** Datasets with an `update_frequency` are
reviewed on fixed dates, the same for every dataset, so they come up
together:

| `update_frequency` | Review dates |
| ------------------ | ------------ |
| `quarterly`  | 1 January, 1 April, 1 July, 1 October |
| `biannually` | 1 April, 1 October |
| `annually`   | 1 April |

From a review date on, the report's "Updates due" section lists each
dataset to review until you deal with it, and a second section lists
those coming up in the next 30 days. The console prints the counts.
These are reminders, not findings. A deprecated or tombstoned dataset
is never listed, and a dataset added within 30 days of a review date
skips that date. For each dataset that is due, check whether newer data
exists, then:

| Situation | What to do |
| --------- | ---------- |
| Nothing new yet | `y2y snooze <id>` |
| A correction to the same dataset | Edit the library file in place, then `y2y refresh <id>`. It moves to its next review date by itself. |
| A new edition | Ingest it as a new dataset (set its `update_frequency`), then `y2y update <old id> --set status=deprecated` |
| No more updates expected | `y2y update <id> --set update_frequency=NA` |

Reconcile's own automatic refresh never moves a review date.

**Mutations:** drift on still-canonical files auto-refreshes the
snapshot (changelog `refresh`); renames apply only with
`--fix-renames`. Orphans, ghosts, and schema violations surface for
manual handling — never auto-fixed.

```bash
y2y reconcile
y2y reconcile --deep
y2y reconcile --dry-run
y2y reconcile --fix-renames
```

To restore a backup, pause OneDrive, copy the chosen
`backups\inventory_<date>.db` over `inventory\inventory.db`, then run
`y2y export-xlsx` and `y2y reconcile --deep`.

---

## 5. Export

```
y2y export-xlsx [--out FILE] [--discard-edits]
```

Render the catalogue as a steward-friendly `inventory.xlsx`. The
catalogue is the source of truth: edits to the sheet reach it only
through `y2y apply-edits` (§3). Most mutating commands auto-export, so
manual use is rare. A sheet holding edits that have not been applied is
not overwritten.

| Option            | Description |
| ----------------- | ----------- |
| `--out`           | Output path. Defaults to `inventory/inventory.xlsx` under `--root`. |
| `--discard-edits` | Rewrite the sheet even if it has edits that were never applied. Those edits are lost. |

```bash
y2y export-xlsx
y2y export-xlsx --out /tmp/inventory_snapshot.xlsx
```

### `y2y migrate`

```
y2y migrate [--status]
```

Bring the catalogue up to date with the installed code. A release can
change how the catalogue is laid out (a new column, for example); this
applies every such change the catalogue has not had yet, in order. It
first saves a copy of `inventory.db` in the `backups` folder of the
software folder. It does nothing when the catalogue is already current.

**You rarely run this yourself.** `scripts/update_windows.ps1` runs it
after installing a release, and every `y2y` command makes the same check
when it starts, so a catalogue is never used out of date.

| Option     | Description |
| ---------- | ----------- |
| `--status` | Only list which migrations are applied and which are pending. Changes nothing. |

If a migration fails, the command stops and names the backup. If the
catalogue is newer than the code (after going back to an earlier
release), every command is refused until the code is updated.

```bash
y2y migrate --status
y2y migrate
```

---

## 6. AGOL setup

### `y2y agol-sync login`

```
y2y agol-sync login
```

Interactive OAuth. Requires the OAuth client id in
`Y2Y_AGOL_CLIENT_ID` (or `~/.y2y/agol_config.yaml`). Opens a browser
for consent once; caches credentials at `~/.arcgis/profile_y2y`.

```powershell
$env:Y2Y_AGOL_CLIENT_ID = "<oauth-client-id>"   # or set it once as a User environment variable
y2y agol-sync login
```

### `y2y agol-sync init-categories`

```
y2y agol-sync init-categories [--dry-run] [--yes]
```

Write the canonical AGOL org category schema from `pipeline/taxonomy.py`
(10 top-level categories + 7 Species subcategories). **Destructive** —
categories not in the canonical typology are orphaned, and items tagged
with them lose those tags. Requires org-admin.

| Option      | Description |
| ----------- | ----------- |
| `--dry-run` | Show the diff without writing to AGOL. |
| `--yes`     | Skip the confirmation prompt (for scripting). |

```bash
y2y agol-sync init-categories --dry-run
y2y agol-sync init-categories
```

---

## 7. AGOL: status

```
y2y agol-sync status [--deep]
```

Report how many `active` rows are in each `sync_status` and each
`agol_format`, and list deprecated or tombstoned datasets whose layer is
still on AGOL: those waiting for the next reconcile, and those kept
marked Deprecated with their removal review date. It prints counts, not
one line per dataset.

| Option   | Description |
| -------- | ----------- |
| `--deep` | Also query AGOL for each linked item's modified timestamp and flag rows where AGOL has drifted past `last_synced_at`. |

```bash
y2y agol-sync status
y2y agol-sync status --deep
```

---

## 8. AGOL: push

```
y2y agol-sync push [OPTIONS] [DATASET_ID]
```

Publish or update a dataset (or a batch). The publish target comes from
the row's `agol_format` unless `--target` overrides it. Sharing defaults
to org + Y2Y Conservation Atlas group.

| Option              | Description |
| ------------------- | ----------- |
| `--all-dirty`       | Push every row with `sync_status='pending_push'`. No `DATASET_ID`. |
| `--all-unpublished` | Push every row with `sync_status='unpublished'` — the initial backlog publish. No `DATASET_ID`. |
| `--target`          | `feature-layer` / `vector-tile-layer` / `imagery-layer`. Override the row's `agol_format` for this invocation only (ad-hoc). Not allowed with batch flags. For a durable change use `y2y update <id> --set agol_format=…`. |
| `--dry-run`         | Show the plan without contacting AGOL or mutating the catalogue. |
| `--actor`           | Changelog actor. Defaults to `$USER`. |

**Rules:** `--all-dirty` and `--all-unpublished` are mutually exclusive
and can't take a `DATASET_ID`. Batch per-row failures mark that row
`error` and the batch continues. VTL rows lacking a VTPK fail cleanly
and are reported.

**Per-row footprint on AGOL:** vectors and VTL produce two items — a
private *source* in `_sources/` and the public *service* in the category
folder (the `agol_item_id`). Imagery uses a no-source model (one item).

**Edits made on AGOL are never overwritten unseen.** Before a push
changes an existing layer, it checks whether the AGOL item was changed
after the last sync. If it was, nothing is sent: the change you made in
the catalogue is kept, the row becomes `pending_pull`, and the command
says so. Review with `y2y agol-sync pull <id>`, then `--accept` to keep
the AGOL edit or `--reject` to overwrite it with the catalogue. This
applies to every push, including the automatic one after `update`,
`apply-edits`, `rename` and `refresh`, and the weekly reconcile.

**Data export:** the first time a feature layer is published, push turns
on "Allow others to export to different formats", so anyone in the
organization can download the data from the layer's item page. Later
pushes leave that setting as it is on AGOL, so you can turn it off by
hand for a dataset that must not be downloaded. Vector tile and imagery
layers have no export setting and stay view-only.

**Default style:** the first time any layer is published, push gives it
a standard look: polygons as an outline with no fill, lines and points
in the colour of the dataset's category, continuous rasters on a
viridis ramp and categorical rasters in discrete class colours, both
30% transparent. Every layer is visible at all zoom levels. Styling that came with the data is kept: a raster's
own colour table is used, and a vector tile package you styled by
attribute in ArcGIS Pro is published as built. Later pushes never touch
the style, so anything you change in Map Viewer sticks. If the style
cannot be set, push still succeeds and records an `[agol]` warning.

### Reset a layer to the default style

```
y2y agol-sync restyle [--actor TEXT] [--yes] DATASET_ID
```

Put one published layer back on the standard default style, replacing
any styling saved on the layer in AGOL. Confirmation-prompted unless
`--yes`. Only the drawing style changes: pop-ups and other layer
settings are kept, and a style saved inside a web map is not changed.

The style being replaced is saved first to
`reports/restyle_<dataset_id>_<timestamp>.json`; if that file cannot be
written, the layer is left unchanged. There is no undo command, but the
file holds what is needed to put the old style back by hand. A vector
tile layer built from a package styled by attribute in ArcGIS Pro is
refused. The only catalogue change is the row's sync time, moved forward
so the next reconcile does not report the restyle as an edit made on
AGOL (it is left alone if AGOL already held an edit that has not been
pulled). The run is recorded in the changelog.

| Option    | Description |
| --------- | ----------- |
| `--actor` | Changelog actor. Defaults to `$USER`. |
| `--yes`   | Skip the confirmation prompt. |

```bash
y2y agol-sync push ds_01ABC                       # one row
y2y agol-sync push ds_01ABC --dry-run             # preview
y2y agol-sync restyle ds_01ABC                    # reset to default style
y2y agol-sync push ds_01ABC --target vector-tile-layer
y2y agol-sync push --all-unpublished --dry-run    # preview backlog
y2y agol-sync push --all-unpublished              # publish backlog
y2y agol-sync push --all-dirty                    # push edited rows
```

**Auto-sync:** with `Y2Y_AGOL_AUTO_PUSH=true` (default), catalogue edits
and ingest approvals attempt an immediate best-effort push when you're
logged in. Failures are deferred (changelog-logged, never fatal); the
row waits for the next `reconcile` / `push --all-dirty`. Set
`Y2Y_AGOL_AUTO_PUSH=false` to make all pushes manual.

---

## 9. AGOL: the weekly sync and group audit

These are steps 3 and 4 of `y2y reconcile` (§4). There is no separate
command: `y2y agol-sync reconcile` was removed in 0.9.1.

**Sync.** First, deal with every `deprecated` or `tombstoned` row that is still
linked to AGOL (the safety net for a removal that could not happen when
the status changed): a tombstoned dataset's layer is deleted; a
deprecated dataset's layer is deleted if nothing uses it, otherwise
kept and marked Deprecated until the next removal review.

**Removal reviews.** On 1 April and 1 October, every deprecated layer
that was kept comes up in the report under "Deprecated layers still on
AGOL: delete or snooze", with the web maps that use it and its request
count. It stays in every report until you do one of the two:

```bash
y2y agol-sync unpublish ds_01OLD     # delete the layer from AGOL
y2y snooze ds_01OLD                  # keep it until the next review
```

Then, for every `active` row: push `pending_push` (failures → `error`); check
`clean` rows for AGOL-side drift (item `modified` > `last_synced_at`) and
flag drifted ones `pending_pull`; retry `error` rows once; skip
`unpublished` / `pending_pull` / `conflict`.

**Group audit.** The catalogue is the source of truth for the Y2Y
Conservation Atlas group. A layer belongs in the group only if `y2y`
published it from the catalogue. Web maps are the one exception: they
are the Atlas template maps and are listed as expected. There is no
way to mark any other layer as accepted. Each run (including
`--dry-run`) compares the group with the catalogue and reports:

- **Shared to the group by this run.** A catalogue dataset that was on
  AGOL but not in the group is shared to the group automatically, and
  listed so you know it happened. (With `--dry-run`, or if AGOL refuses,
  it is listed as "still not in the group" instead.)
- catalogue datasets whose AGOL item no longer exists;
- layers in the group that are not in the catalogue, split into those
  hosted by Y2Y and those from outside providers. Someone added these
  by hand. Each one is listed every week until it is ingested through
  `y2y` or removed from the group;
- layers published by the pipeline that no catalogue dataset links to;
- layers of deprecated or tombstoned datasets (not those kept for a
  removal review).

Only what needs fixing is listed. The Atlas template web maps and
other items that are not layers (apps, dashboards) are expected and
are not shown, and when the group and the catalogue agree the report
has no group audit section at all.

Apart from sharing a catalogue dataset to the group, the audit changes
nothing. If the group can't be read, the report says the audit did not
run and the rest of the reconcile is unaffected.

**External services.** Each run also asks the provider's service of
every active external layer whether it still answers. The ones that do
not are listed under "External services not responding" in the report.
Nothing is changed: try the address in a browser, then either set the
new address with `y2y update <id> --set source_url=...` or deprecate
the dataset.

Scheduling samples for macOS (launchd) and Linux (cron) are in
`DESIGN.md §15`. There is no Windows sample yet; on Windows run
`y2y reconcile` by hand once a week, with OneDrive sync paused.

---

## 10. AGOL: pull

```
y2y agol-sync pull [OPTIONS] [DATASET_ID]
```

Resolve catalogue ↔ AGOL drift. Three single-row modes plus a batch
surface mode.

| Option          | Description |
| --------------- | ----------- |
| (no flag)       | Fetch + diff + mark `sync_status='conflict'`, log the per-field diff. No data changes. |
| `--accept`      | Catalogue absorbs AGOL's drifted text fields (title, summary, description, tags, acknowledgements, terms_of_use). Lists what will change and asks first. Marks `clean`. |
| `--reject`      | Re-push catalogue values to AGOL, overwriting the drift. (Flips to `pending_push`, then pushes.) |
| `--all-pending` | Surface diffs for every `pending_pull` row. With `--accept`: accept every layer waiting on a pull (`pending_pull` or `conflict`) after one list and one confirmation. Not with `DATASET_ID` or `--reject`. |
| `--yes`, `-y`   | With `--accept`: do not ask for confirmation. |
| `--actor`       | Changelog actor. Defaults to `$USER`. |

`--accept` skips the `categories` field — it's filesystem-bound; change
a dataset's category with `y2y rename` (a file move), not a pull.

```bash
y2y agol-sync pull ds_01ABC               # surface the diff
y2y agol-sync pull ds_01ABC --accept      # take AGOL's text edits
y2y agol-sync pull ds_01ABC --reject      # re-assert the catalogue
y2y agol-sync pull --all-pending          # review all drifted rows
y2y agol-sync pull --all-pending --accept # take AGOL's edits for all of them
```

### Formatting a description

The `description` is the one field that keeps formatting on ArcGIS
Online. Type these marks in the description cell (`pending.xlsx` or
`inventory.xlsx`) or in `y2y update --set description="..."`:

| Formatting    | Type in the cell                  |
| ------------- | --------------------------------- |
| New paragraph | a blank line                      |
| Line break    | a new line in the cell (Alt+Enter) |
| Bold          | `**text**`                        |
| Italic        | `*text*`                          |
| Bullet list   | lines starting with `- ` (or `* `) |
| Numbered list | lines starting with `1. `, `2. `  |
| Link          | `[label](https://...)`            |

Excel reads a cell that starts with `-` as a formula, so if the
description begins with a list, start those lines with `* ` instead.
A bare web address becomes a clickable link. To show a `*` as itself
next to text, put a backslash before it (`\*`). HTML typed in the cell is
not interpreted; it shows as typed. `summary`, `terms_of_use` and
`acknowledgements` are plain text: marks typed there show as typed.

You can also style the description on the layer's ArcGIS Online item
page and bring it back with `pull --accept`. The catalogue keeps
paragraphs, line breaks, bold, italic, lists and links. A heading comes
back as a bold line. Anything else (colour, font size, underline,
alignment, images, tables) is listed before you confirm and is then
removed from ArcGIS Online too, so both sides match. The words are
always kept.

---

## 11. AGOL: adopt

```
y2y agol-sync adopt [--actor TEXT] DATASET_ID
```

Bring a manually-published item under sync management: for a row whose
`agol_item_id` is set but `sync_status='unpublished'`, fetch the AGOL
item, diff it field-by-field, and mark the row `clean` (matched) or
`conflict` (drifted — resolve via `pull`). Never mutates AGOL. (Migration
009 ran this across all candidates at once; this is the ad-hoc form.)

| Option    | Description |
| --------- | ----------- |
| `--actor` | Changelog actor. Defaults to `$USER`. |

```bash
y2y agol-sync adopt ds_01ABC
```

---

## 12. AGOL: usage and unpublish

```
y2y agol-sync usage DATASET_ID
```

Show whether a dataset's AGOL layer is still being used: the web maps
and scenes in the organisation that contain it, and the number of
requests it received in the last six months. Read-only. Sign in as an
administrator, or only the maps shared with you are scanned. This is
the check that decides, when a dataset is deprecated, whether its layer
is deleted or kept.

```bash
y2y agol-sync usage ds_01ABC
```


```
y2y agol-sync unpublish [--actor TEXT] [--yes] DATASET_ID
```

Permanently delete the AGOL service + any linked source item, then clear
`agol_item_id` / `agol_published_at` / `last_synced_at` and set
`sync_status='unpublished'`. The catalogue row keeps its status; an
`active` row can be re-pushed. Confirmation-prompted unless `--yes`.

Use this to take an **active** dataset off AGOL, or to delete the
layer of a deprecated dataset that was kept because it was still in
use. Tombstoning a dataset does the same removal automatically, and so
does deprecating one whose layer nothing uses.

If AGOL refuses to delete the layer (delete protection, a dependent
hosted view, a network error), the command fails, the link is **kept**
and the row is set to `sync_status='error'`, because the layer is still
live. Fix the cause on AGOL and run it again. A failure to delete only
the linked source item is recorded as an `[agol]` warning (in
`internal_notes` + the changelog) and does not block the unlink.

| Option    | Description |
| --------- | ----------- |
| `--actor` | Changelog actor. Defaults to `$USER`. |
| `--yes`   | Skip the confirmation prompt. |

```bash
y2y agol-sync unpublish ds_01ABC
y2y agol-sync unpublish ds_01ABC --yes
```

---

## 13. Vector Tile Layer workflow

The pipeline never imports arcpy — the steward builds the VTPK once per
source-data change in ArcGIS Pro.

```bash
# 1. Set the target on the row:
y2y update ds_01ABC --set agol_format=vector-tile-layer

# 2. In ArcGIS Pro: open the GPKG → Share As → Vector Tile Package →
#    save as <file_stem>.vtpk (matching the catalogue file's stem).

# 3. Drop the .vtpk in queue/incoming/, then file it into library/vtpk/:
y2y ingest          # scan recognises the .vtpk extension

# 4. Publish:
y2y agol-sync push ds_01ABC
```

A GPKG and its same-stem `.vtpk` dropped together in `queue/incoming/`
are auto-paired during scan and both land on approve. `y2y reconcile`
flags VTL rows whose VTPK is **missing** or **stale** (older than the
source GPKG), and `.vtpk` files on disk with no matching VTL row
(**orphan**). Refreshing a VTL: rebuild the VTPK in Pro, re-ingest, push
— the source is re-published and the VTS item id stays stable.

---

## 14. Reference tables

### `sync_status` values

| Value          | Meaning |
| -------------- | ------- |
| `unpublished`  | Never pushed (or torn down by `unpublish`). |
| `clean`        | Catalogue ↔ AGOL in sync. |
| `pending_push` | Catalogue edited since last sync; owes a push. |
| `pending_pull` | AGOL modified since last sync; needs a `pull`. |
| `conflict`     | Diff surfaced, awaiting steward resolution. |
| `error`        | Last push failed; `reconcile` retries once. |

### State transitions

```
unpublished ──push────────────────> clean
unpublished ──adopt(match)─────────> clean
unpublished ──adopt(drift)─────────> conflict
clean ──catalogue edit─────────────> pending_push
clean ──reconcile finds AGOL drift─> pending_pull
pending_push ──push ok─────────────> clean
pending_push ──push fails──────────> error
pending_pull ──pull --accept|reject> clean
pending_pull ──pull (no flag)──────> conflict
conflict ──pull --accept───────────> clean
conflict ──pull --reject───────────> clean (via pending_push)
error ──reconcile retry ok─────────> clean
any-with-item ──unpublish──────────> unpublished
any-with-item ──unpublish refused──> error (link kept)
any-with-item ──tombstone──────────> unpublished (layer removed)
any-with-item ──deprecate, unused──> unpublished (layer removed)
any-with-item ──deprecate, in use──> unchanged (layer kept, Deprecated)
```

### `agol_format` values

| Value               | Source format | AGOL result |
| ------------------- | ------------- | ----------- |
| `feature-layer`     | geopackage    | Hosted Feature Layer (default for GPKG). |
| `imagery-layer`     | geotiff       | Hosted Imagery Layer (default for GeoTIFF; no-source model). |
| `vector-tile-layer` | geopackage    | Vector Tile Layer — needs a steward-built VTPK (§13). |
| `external-layer`    | none          | A Y2Y-owned item that points at another organisation's service. Set only for addresses in `external_layers.txt` (§2); no data is uploaded. |

**Choosing for a vector.** Keep `feature-layer` when staff need to query,
filter, edit or download the data. Consider `vector-tile-layer` for a
backdrop or context layer, or a large layer that is mostly just viewed. A
large layer that people still need to download can go up as vector tiles,
with its description pointing to the source GeoPackage on SharePoint.
About 100 MB (`source_size_mb` in the review sheet) is a good point to
start weighing it, not a hard rule: it depends on the layer. Feature
storage costs about 2.4 credits per 10 MB per month; tile storage costs
about 1.2 credits per GB per month.

### Environment variables

| Variable              | Default | Purpose |
| --------------------- | ------- | ------- |
| `Y2Y_ROOT`            | —       | The data root, used when `--root` is not given. |
| `Y2Y_AGOL_CLIENT_ID`  | —       | OAuth client id; required for `login`. Keep out of git. |
| `Y2Y_AGOL_AUTO_PUSH`  | `true`  | Auto-push on catalogue edits / ingest approvals. `false` = all pushes manual. |
| `Y2Y_AGOL_TEST_PRIVATE` | `false` | **Test machines only.** `true` = everything this machine publishes is private to its owner and is not shared to the organisation or the Atlas group, and reconcile does not share anything to the group. Never set it on the steward's machine. |
| `Y2Y_AGOL_PROFILE`    | `y2y`   | Override the cached OAuth profile name. |
| `Y2Y_BACKUP_DIR`      | `backups` in the software folder | Where the copy of the catalogue goes before a migration. |
| `Y2Y_PENDING_DIR`     | `pending` in the software folder | Where the review sheet `pending.xlsx` is kept. Keep it outside any synced folder. |

Optional config file: `~/.y2y/agol_config.yaml` (portal URL, profile
name, group name, client id). Resolved group id cached in
`~/.y2y/agol_group_cache.json`.

### Directory layout

| Path                       | Role |
| -------------------------- | ---- |
| `queue/incoming/`          | Drop new source files (+ `.vtpk`) here. |
| `queue/processing/`        | Staged source files, one folder per dataset, until approved. |
| `pending/` (software folder, not the data root) | `pending.xlsx` review sheet during ingest. |
| `queue/rejected/`          | Rejected files + `.rejected.yaml` sidecars. |
| `queue/archived/`          | Source bundles, post-approval. |
| `library/spatial/`         | Canonical typed datasets (source-of-truth files). |
| `library/vtpk/`            | Ingested VTPKs for VTL rows. |
| `inventory/inventory.db`   | **The catalogue — source of truth.** |
| `inventory/inventory.xlsx` | Rendered view of the catalogue. Edits reach the catalogue only through `y2y apply-edits`. |
| `reports/`                 | Weekly reconcile reports. |
| `.y2y/`                    | Thumbnail + group-id caches (git-ignored). |

### Sharing

Every published dataset is shared to the organisation and the Y2Y
Conservation Atlas group. There is no per-dataset override: the
catalogue is the source of truth for the group. (Live tests on a
development machine set `Y2Y_AGOL_TEST_PRIVATE=true` so test layers
stay private; see the environment variables above.)

---

## 15. Workflows / recipes

### First-time AGOL setup
```powershell
$env:Y2Y_AGOL_CLIENT_ID = "<oauth-client-id>"
y2y agol-sync login
y2y agol-sync init-categories --dry-run
y2y agol-sync init-categories
```

### Ingest a batch end-to-end
```powershell
# drop files into queue\incoming\
y2y ingest
start C:\Y2Y\y2y-spatial-library\pending\pending.xlsx  # fill fields, set ready=TRUE
y2y ingest --approve
y2y reconcile --deep                       # confirm catalogue ↔ filesystem 1:1
```

### Initial bulk publish of the backlog
```bash
y2y agol-sync push --all-unpublished --dry-run    # review
y2y agol-sync push --all-unpublished              # publish
y2y reconcile                                      # retry any errors, get report
```

### Controlled first publish (no auto-sync noise during ingest)
```powershell
$env:Y2Y_AGOL_AUTO_PUSH = "false"        # this PowerShell window only
# ... ingest the whole backlog ...
Remove-Item Env:Y2Y_AGOL_AUTO_PUSH
y2y agol-sync push --all-unpublished
```

### Edit metadata and let it propagate
```bash
y2y update ds_01ABC --set summary="Revised" --set tags="a;b;c"
# auto-pushes if logged in; otherwise next reconcile picks it up
```

### Replace a dataset with a new edition
```bash
# ingest the new edition as its own dataset, then retire the old one
y2y update ds_01OLD --set status=deprecated
# confirms, then removes the old layer from AGOL; file + row are kept
```

### Handle a dataset that is due for an update
```bash
y2y reconcile                                # report lists it under "Updates due"
y2y snooze ds_01ABC                          # nothing new yet: ask again at the next review date
# or, after editing the library file in place:
y2y refresh ds_01ABC                         # moves to its next review date
```

### Resolve AGOL-side edits
```bash
y2y reconcile                     # flags drifted rows pending_pull
y2y agol-sync pull --all-pending  # review each diff
y2y agol-sync pull ds_01ABC --accept   # or --reject, per row
y2y agol-sync pull --all-pending --accept   # or accept all of them at once
```

### Full health check
```bash
y2y reconcile --deep              # files, AGOL sync, Atlas group, updates due
y2y agol-sync status --deep       # AGOL sync state + drift
pytest tests/                      # test suite (dev only)
```
