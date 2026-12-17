# Changelog

Releases of the `y2y` pipeline code. The newest release is at the top. Each
release is a git tag (`vX.Y.Z`) on `main`, and `y2y --version` prints the
version that is installed.

## 0.9.5 - unreleased

- The code has moved to a new GitHub address:
  https://github.com/earthlineanalytics/y2y-spatial-library. The update
  script now points an existing install at the new address by itself, so
  there is nothing to do by hand. The clone command in
  `ONBOARDING_WINDOWS.md` uses the new address.

## 0.9.4 - 2026-12-16

- The review sheet has moved out of the synced data folder. `pending.xlsx`
  is now kept in the software folder, at
  `C:\Y2Y\y2y-spatial-library\pending\pending.xlsx`. In the SharePoint
  folder, Excel opened it read-only after every ingest ("unsaved merge
  changes"), because `y2y` rewrites the file and Excel keeps its own synced
  copy. `y2y ingest` prints where the sheet is. Source files still go in the
  data folder's `queue\incoming`, as before.
- Rows still waiting in the old sheet (`queue\processing\pending.xlsx`) are
  carried over automatically the next time `y2y ingest` runs, and the old
  sheet is removed. Nothing needs to be retyped.

## 0.9.3 - 2026-12-08

- Formatted descriptions. A dataset's `description` can now carry simple
  formatting that shows on ArcGIS Online: a blank line starts a new
  paragraph, a new line in the cell is a line break, `**text**` is bold,
  `*text*` is italic, lines starting with `- ` or `1. ` make a list, and
  `[label](https://...)` is a link. A bare web address becomes a clickable
  link. Descriptions already in the catalogue need no change, and their line
  breaks now show on ArcGIS Online. `summary`, `terms_of_use` and
  `acknowledgements` stay plain text.
- Style a description on ArcGIS Online and bring it back.
  `y2y agol-sync pull <id> --accept` stores the description with those marks
  instead of HTML. A heading comes back as a bold line. Styling the catalogue
  cannot hold (colour, font size, underline, alignment, images, tables) is
  listed first and, once you confirm, removed from ArcGIS Online as well, so
  both sides match. The words are always kept.
- `y2y agol-sync pull --all-pending --accept` accepts every layer that is
  waiting on a pull, after one list and one confirmation. `--yes` skips the
  question.
- A push no longer overwrites an edit made on ArcGIS Online that has not been
  pulled yet. If the layer was changed on ArcGIS Online after the last sync,
  the push stops, your catalogue change is kept, and the layer is flagged for
  `y2y agol-sync pull`. `pull --reject` still overwrites on purpose.
- The weekly check no longer reports a description as edited just because
  ArcGIS Online stored the same formatting in a different way.

## 0.9.2 - 2026-12-07

- `y2y ingest --approve` no longer fails with "source file ... not found in
  queue/processing" on rows that were already approved. This happened when an
  older copy of `pending.xlsx` came back after an approve (for example when
  Excel or OneDrive merged copies of the sheet). A row whose dataset is
  already in the catalogue is now removed from the sheet, and the command
  says how many it removed.
- A row that has no files and is not in the catalogue now says so plainly and
  says what to do: delete the row, and ingest the files again if needed.
- Approve saves `pending.xlsx` after each dataset instead of once at the end,
  so stopping partway through does not leave approved rows in the sheet.

## 0.9.1 - 2026-12-03

- Edit many datasets at once in Excel. Edit the blue and orange columns of
  `inventory.xlsx`, save, close Excel, and run the new `y2y apply-edits`. It
  lists every change and asks before applying. Each change goes through the
  same checks as `y2y update`, with a changelog entry per dataset; one invalid
  cell stops the whole batch. The catalogue is backed up first and is still
  the source of truth. Any column `y2y update` accepts can be edited this
  way, including columns added in future. `--dry-run` only lists.
- `inventory.xlsx` has dropdowns on `update_frequency`, `status`,
  `authoritative`, `agol_format` and `classification`.
- A sheet with edits that have not been applied is no longer overwritten by
  other commands. `y2y export-xlsx --discard-edits` throws the edits away.
- One weekly command. `y2y reconcile` now does the whole weekly check and
  writes ONE report: files against the catalogue, the ArcGIS Online sync
  (push pending changes, retry errors, remove retired layers, flag layers
  edited on AGOL), the Atlas group audit, and the updates due. The report
  opens with a "Needs your attention" list. The ArcGIS Online connection is
  checked first: if it is not working, the command stops before changing
  anything, so the connection gets fixed and the check is run again.
  `--local` runs the other checks without ArcGIS Online on purpose.
- The weekly report shows only what there is to report. After "Needs your
  attention" and the files summary, a section that would say "none" is left
  out, and rows confirmed unchanged on ArcGIS Online are not listed.
- The weekly report has a plain date in its name and title, for example
  `reports/reconcile_2026-12-01.md` and "Weekly reconcile report: 1 December
  2026". A second run on the same day is saved as `reconcile_2026-12-01_2.md`.
- **Removed:** `y2y agol-sync reconcile`. Run `y2y reconcile` instead. Any
  scheduled job that calls the old command must be changed.
- New `y2y reconcile` options: `--dry-run` (change nothing anywhere),
  `--local` (skip the AGOL steps) and `--agol` (run the AGOL steps on a
  machine where `Y2Y_AGOL_AUTO_PUSH=false`; they are skipped there
  otherwise).
- Automatic catalogue backup. Every `y2y reconcile` saves a dated copy of
  `inventory.db` to a `backups` folder inside the software folder (outside
  SharePoint, never in git) and keeps the newest 8. Nothing to set up.
- Atlas group audit: the catalogue is now the source of truth for the Y2Y
  Conservation Atlas group. Web maps are the expected Atlas template maps
  and are not listed. Any other layer that did not come from the catalogue is
  listed in every weekly report until it is ingested through `y2y` or
  removed from the group. A catalogue dataset that is on AGOL but not in
  the group is shared to the group automatically and listed in the report.
- **Removed:** the `--sharing` option of `y2y agol-sync push`. Every
  published dataset is shared to the organisation and the group.
- For live tests only: with `Y2Y_AGOL_TEST_PRIVATE=true` set on a test
  machine, everything it publishes stays private and outside the Atlas
  group. Never set on the steward's machine.
- Catalogue migrations are now automatic. `scripts/update_windows.ps1` brings
  the catalogue up to date as its last step, and every `y2y` command checks it
  when it starts. Pending migrations (011 onward) are applied in order, after
  a copy of `inventory.db` is saved in the `backups` folder of the software
  folder. A catalogue that is newer than the code is refused. No migration
  script needs to be run by hand any more.
- New `y2y migrate` applies pending migrations on request, and
  `y2y migrate --status` lists what a catalogue has had.
- Deprecating a dataset no longer always deletes its ArcGIS Online layer.
  The layer is deleted straight away only if no web map in the organisation
  uses it and it has had no requests in the last six months. Otherwise it
  stays on ArcGIS Online with the Deprecated badge, and from the next removal
  review (1 April or 1 October) the reconcile report asks the steward to
  delete it (`y2y agol-sync unpublish <id>`) or snooze it to the following
  review. Tombstoning still deletes the layer at once.
- New `y2y agol-sync usage <id>` lists the web maps that use a dataset's
  layer and its request count for the last six months.
- New catalogue column `agol_removal_review_date`, added to an existing
  catalogue by migration 014.
- New: external reference layers. A layer that another organisation
  hosts (for example a provincial map service) can be added without
  downloading it. Save its service address in
  `queue\incoming\external_layers.txt`, one address per line, and run
  `y2y ingest`: each address becomes a row in the review sheet. After
  `y2y ingest --approve` it has a catalogue row and a Y2Y-owned ArcGIS
  Online item with our own title, tags, category and terms of use. The
  data keeps streaming from the provider, so it uses no ArcGIS Online
  storage credits. Only public services are supported. Every ingestion
  goes through the ingestion folder; there is no command that takes an
  address.
- A WMS or WFS link from the BC Data Catalogue (`openmaps.gov.bc.ca`) can
  be pasted into `external_layers.txt` as it is. `y2y ingest` finds the
  same layer's ArcGIS address and uses that; the `notes` column of the
  review sheet says so. A layer with no ArcGIS address is refused with
  the reason. A WMS layer is never published, and WFS is not supported
  yet. WMS and WFS links from other providers are refused.
- External layers have `agol_format` = `external-layer`, a `source_url`
  and no library file. Every other field works as for a file dataset,
  including the ArcGIS Online metadata, `update_frequency`, `y2y snooze`
  and the deprecation rules. `y2y refresh` on an external layer checks
  the provider's service and moves a due update date on. `y2y update`
  can change their `category`, `subcategory` and `source_url`.
  `y2y reconcile` lists external services that no longer
  answer, and the group audit points out a provider's own item that is
  still in the group next to ours.
- Migration 015 rebuilds the `datasets` table for this (new `source_url`
  column; the library-file columns may be empty for external layers).
  Every row keeps every value. It is applied automatically, after a
  backup, like every migration from this release on.
- The review sheet (`pending.xlsx`) has a new grey `source_size_mb` column,
  filled at scan with the size of the source file, to help the steward
  choose `agol_format`. It is not stored in the catalogue.
- Documented how to choose between `feature-layer` and `vector-tile-layer`,
  with the ArcGIS Online credit cost of each.
- Updates now install the latest release only. `scripts/update_windows.ps1`
  and `scripts/setup_windows.ps1` fetch the release tags and switch the code
  to the newest `vX.Y.Z`, instead of pulling whatever is on `main`.
  `update_windows.ps1 -Version vX.Y.Z` goes back to an earlier release.
- Windows onboarding now installs Python 3.13, Git and the Visual C++
  Redistributable with `winget`. The python.org and git-scm.com installers
  remain as the fallback.
- Update tracking. A new steward-filled column, `update_frequency`, in the
  review sheet and in `inventory.xlsx`: `NA` (pre-filled, no updates expected),
  `quarterly`, `biannually` or `annually`. The cell is required.
- Reviews fall on fixed dates, the same for every dataset, so they come up
  together: quarterly on 1 January, 1 April, 1 July and 1 October; biannually
  on 1 April and 1 October; annually on 1 April. A dataset added within 30 days
  of a review date skips that date.
- `y2y reconcile` now reminds the steward: from a review date on, its report
  has an "Updates due" section listing the datasets to review, plus those
  coming up in the next 30 days. A reminder is not counted as a reconcile
  finding. The pipeline keeps each dataset's review date in a new
  `next_update_due` column.
- New `y2y snooze <id>` moves a dataset to its next review date (`--until
  YYYY-MM-DD` picks another date). `y2y refresh` on a dataset that was due does
  the same. Neither `snooze` nor a change of `update_frequency` sends anything
  to ArcGIS Online.
- Migration 013 adds the two columns to an existing catalogue.
- Fixes from the 0.9.0 Windows test:
  - `y2y agol-sync restyle` now moves the dataset's sync time forward, so the
    next reconcile no longer flags the layer as changed on ArcGIS Online.
  - A dataset whose tags are `NA` no longer gets a single blank tag on ArcGIS
    Online.
  - Pushing metadata no longer removes ArcGIS Online's own item keywords, such
    as "Tiled Imagery".
  - `y2y agol-sync reconcile --dry-run` reports rows it would remove (or keep
    as Deprecated) or push as `would_remove` and `would_push` instead of
    `skipped`.
  - A file name containing "wildlife" is now guessed as Connectivity &
    Wildlife Movement instead of Species, which needs a subcategory.

## 0.9.0 - 2026-11-24

Pilot release for the first deployment on the data steward's Windows machine.

- Added `y2y --version`.
- Newly published feature layers now let organization members export the data
  ("Allow others to export to different formats"). Turning it off by hand on
  ArcGIS Online is respected by later pushes.
- Newly published layers now get a standard default style: polygons as an
  outline with no fill, lines and points in the colour of the dataset's
  category, continuous rasters on a viridis ramp and categorical rasters in
  colour-blind-friendly class colours, both 30% transparent. Every layer is
  visible at all zoom levels. The style is set
  once, on first publish. Later pushes and reconcile never touch it, so a
  style changed by hand on ArcGIS Online is kept. The colours and defaults are
  a first version, to be checked and reviewed with the data steward for 0.9.1.
- Styling that comes with the data is kept. Ingest now copies a raster's
  colour table into the library file, and publishing uses it. A vector tile
  package styled by attribute in ArcGIS Pro is published as built.
- New `y2y agol-sync restyle <id>` resets one published layer to the standard
  default style, after a confirmation. It saves the style it replaces to
  `reports/restyle_<dataset_id>_<timestamp>.json` first.
- Fixed: on Windows, ingest stored a dataset's `file_path` with backslashes, so
  `y2y reconcile` reported every dataset as missing or orphaned. Paths are now
  stored with forward slashes on every system, and `y2y rename` accepts a path
  typed with backslashes.
- Fixed: rasters are now published as tiled imagery layers. The dynamic
  imagery layers the pipeline made before did not open in Map Viewer.
- Fixed: retiring a dataset marked authoritative failed, because ArcGIS
  Online puts delete protection on authoritative layers. Removal now turns
  the protection off first, and deletes nothing if that fails.
- The version is now set in one place, `pipeline/__init__.py`.
- Added `six` to the dependencies. A fresh install was missing it, which broke
  publishing rasters as imagery layers.
- Added `CLAUDE.md` and this changelog.
- Windows setup now targets Python 3.13 (3.12 also works) and refuses 3.14 and
  newer, where the install fails because fiona has no build yet.
- Windows installs and updates now use the tested package versions pinned in
  `constraints-windows.txt`.
- `setup_windows.ps1` now runs the full test suite and reports the result.
- Replaced a deprecated geopandas call in the tests. geopandas 1.0 or newer is
  now required.
- New header colours in `pending.xlsx` and `inventory.xlsx`, with a `legend`
  tab in each. Blue columns are filled by the steward and published to ArcGIS
  Online, orange columns are filled by the steward and stay in the catalogue,
  grey columns are filled by the pipeline, and mauve columns are written by
  the ArcGIS Online sync. A lighter shade marks an optional column. Columns
  are laid out in that order, after `ready` and `_validation_error`. The grey
  block runs dates, source columns, library columns, then checksum and sizes.
- `tags` can now say "no tags": enter `NA` (any letter case) on its own. The
  cell still cannot be empty, `NA` cannot be mixed with real tags, and it is
  never published as a tag. Tags may be separated with `;` or `,`, and
  duplicates are dropped.
- New `authoritative` column (`yes` / `no`, pre-filled `yes`), in the review
  sheet, the inventory and `y2y update`. An existing catalogue needs
  migration 011; a new one already has the column.
- Pushing to ArcGIS Online now sets the item's "Authoritative" badge from that
  column, and removes it when the column says `no`. This needs an account
  that is an administrator or has the privilege to mark content as
  authoritative. Without it the push still succeeds and a warning is written
  to `internal_notes` and the changelog.
- `title` is pre-filled in the review sheet with the source file name, minus
  its extension, as a starting point to edit.
- `temporal_start` and `temporal_end` can now be filled, in the review sheet
  and with `y2y update`.
- Renamed the catalogue columns `format` and `crs` to `library_format` and
  `library_crs`, so they read clearly beside `source_format` and
  `source_crs`. An existing catalogue needs migration 012; a new one already
  has the new names.
- `agol_item_id` is no longer filled in the review sheet. The first push to
  ArcGIS Online writes it.
- `y2y agol-sync reconcile` now audits the Y2Y Conservation Atlas group. The
  weekly report lists layers in the group that the catalogue does not track,
  and catalogue datasets on ArcGIS Online that are not shared to the group.
  The audit only reports; it changes nothing.
- A push that cannot share its layer to the group now records a warning
  instead of passing silently.
- Setting a dataset to `deprecated` now removes its layer from ArcGIS Online.
  `y2y update <id> --set status=deprecated` warns, asks for confirmation
  (`--yes` skips it), then deletes the layer and its source item. The library
  file and the catalogue row are kept. Setting the status back to `active`
  publishes the dataset again as a new item.
- `y2y tombstone` now removes the dataset's ArcGIS Online layer as well.
  Running `y2y agol-sync unpublish` first is no longer needed.
- `y2y agol-sync reconcile` removes the layer of any deprecated or tombstoned
  dataset that is still on ArcGIS Online, so a removal that could not happen
  at the time (offline, expired sign-in) completes on the next run.
  `--dry-run` lists what would be removed, and `y2y agol-sync status` lists
  the datasets that are waiting.
- If ArcGIS Online refuses to delete a layer, `unpublish` now keeps the
  catalogue link and marks the row `error`, instead of forgetting a layer
  that is still live.
- A deprecated dataset is no longer left stuck in `pending_push`.

## 0.1.0

Development versions before releases were tracked. See the git history.
