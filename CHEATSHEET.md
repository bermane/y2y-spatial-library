# Y2Y Spatial Library — One-Page Cheat Sheet

Everyday commands. Full detail in `COMMAND_REFERENCE.md`. Design in `DESIGN.md`.

```powershell
# START OF SESSION (run once per new PowerShell window)
C:\Y2Y\y2y-spatial-library\.venv\Scripts\Activate.ps1
# then pause OneDrive sync: system tray -> OneDrive -> gear -> Pause syncing
```

`inventory/inventory.db` is the source of truth. The xlsx is a view of it: edits made there reach the catalogue only through `y2y apply-edits`. AGOL is downstream.
Commands are shown for Windows PowerShell. The data folder is the one `Y2Y_ROOT` points to.
`<id>` is a dataset's `dataset_id` (`ds_01…`): look it up in `inventory\inventory.xlsx`.

---

### Ingest new data  ·  scan → review → approve
```powershell
y2y ingest                                            # scan queue\incoming\ → pending.xlsx
start C:\Y2Y\y2y-spatial-library\pending\pending.xlsx  # fill fields, set ready=TRUE, close Excel
y2y ingest --approve                                  # validate + file into library + catalogue + publish
y2y agol-sync status                                  # clean = published; unpublished = push it by hand
```
Sheet colours: **blue** = you fill, goes to ArcGIS Online · **orange** = you fill, stays in the catalogue · **grey / mauve** = don't touch (lighter shade = optional; see the `legend` tab). `tags`: separate with `;`, or enter `NA` for none. `category` must be one of the 10 exact names (reference §2). Rasters need `classification`: `continuous` or `categorical`. `update_frequency`: `quarterly`, `biannually` or `annually`, or leave `NA` if no updates are expected.

### Add a layer another organisation hosts  ·  no download, no storage credits
```powershell
notepad "$env:Y2Y_ROOT\queue\incoming\external_layers.txt"  # one address per line (.../MapServer/8), save, close
y2y ingest                                            # each address → a row in pending.xlsx
start C:\Y2Y\y2y-spatial-library\pending\pending.xlsx  # fill fields, set ready=TRUE, close Excel
y2y ingest --approve                                  # catalogue row + our own AGOL item pointing at their service
```
The address is the URL on the provider's ArcGIS Online item page. A WMS link from the BC Data Catalogue also works: `y2y ingest` converts it to the ArcGIS address, and the `notes` column says so. An address that could not be added stays in the file with the reason printed.
Put the provider's licence in `terms_of_use`. Leave `agol_format` (`external-layer`), `source_url` and `target_filename` alone. All other fields work as for a file, including `update_frequency`. Change its category later with `y2y update <id> --set category="…"`. When it is due for an update, check the provider's layer, then `y2y refresh <id>`.

### Edit / move / remove
```powershell
y2y update <id> --set summary="…" --set tags="a;b;c"   # change metadata fields
y2y rename <id> "Water/streams_v2.gpkg"                # move within library/
y2y refresh <id>                                       # re-stat after in-place edit
y2y snooze <id>                                        # update not ready yet: ask again at the next review date
y2y update <id> --set update_frequency=annually        # NA / quarterly / biannually / annually
y2y apply-edits                                        # bring in edits made in inventory.xlsx (many datasets at once)
y2y update <id> --set status=deprecated                # retire: off AGOL unless in use, file + row kept
y2y tombstone <id> --reason "…"                        # soft-delete + erase file, off AGOL
```

Many datasets at once: open `inventory\inventory.xlsx`, edit the **blue** and **orange** columns, save, **close Excel**, then run `y2y apply-edits`. It lists every change and asks before applying. `y2y apply-edits --dry-run` only lists.

### Weekly check
```powershell
y2y reconcile                # everything: files, AGOL sync, Atlas group audit, updates due. One report.
y2y reconcile --deep         # same, and recompute checksums
y2y reconcile --dry-run      # change nothing; the report shows what a normal run would do
y2y reconcile --local        # skip the AGOL steps (only when AGOL is down)
y2y export-xlsx              # re-render inventory.xlsx (usually automatic)
y2y migrate --status         # is the catalogue up to date? (updates are automatic)
```

### Publish to AGOL
```powershell
y2y agol-sync status                         # counts of active rows by sync state
y2y agol-sync push <id> [--dry-run]          # publish/update one row
y2y agol-sync push --all-unpublished         # initial bulk publish of the backlog
y2y agol-sync push --all-dirty               # push every pending_push row
y2y agol-sync restyle <id>                   # reset one layer to the default style (backs up the old one)
```

### Resolve AGOL drift
```powershell
y2y agol-sync pull <id>             # show diff, mark conflict
y2y agol-sync pull <id> --accept   # catalogue absorbs AGOL's text fields (lists changes, asks first)
y2y agol-sync pull --all-pending --accept   # same, for every layer edited on AGOL
y2y agol-sync pull <id> --reject   # re-push catalogue, overwrite AGOL
y2y agol-sync unpublish <id>       # take an active dataset off AGOL; keep row
```

---

**`sync_status`:** `unpublished` → `clean` ⇄ `pending_push` / `pending_pull` → `conflict` / `error`
**Formatting a `description`:** blank line = new paragraph · `**bold**` · `*italic*` · lines starting `- ` or `1. ` = list · `[label](https://...)` = link. Or style it on the AGOL item page, then `pull --accept`: colour, font size, underline, images and tables are not kept. Summary, terms of use and acknowledgements stay plain text.
**Edited on AGOL:** a push never overwrites an AGOL edit you have not pulled. It stops and says so; run `y2y agol-sync pull <id>` then `--accept` or `--reject`.
**`agol_format`:** `feature-layer` (vector) · `imagery-layer` (raster) · `vector-tile-layer` (vector + VTPK) · `external-layer` (another organisation's service, set for addresses in `external_layers.txt`)
**Which one:** `feature-layer` if staff query, filter, edit or download it. Consider `vector-tile-layer` for backdrops, or large layers (around 100 MB and up, see `source_size_mb`; a guide, not a rule) that are mostly viewed. Tiles cost far fewer credits to store.
**Auto-sync:** edits & approvals publish to AGOL straight away when logged in. Tombstoning deletes the layer from AGOL (asks first). Deprecating deletes it only if nothing uses it; otherwise it stays, marked Deprecated, until the 1 April / 1 October review (delete with `agol-sync unpublish`, or `y2y snooze`).
**Weekly:** `y2y reconcile`. Read "Needs your attention" at the top of the report. If AGOL is not connected it stops and changes nothing: fix the login and run it again. Each run saves a copy of `inventory.db` to `C:\Y2Y\y2y-spatial-library\backups` (newest 8 kept).
**Atlas group:** every layer in the group must come from the catalogue. Web maps are the only exception. A layer added by hand is listed in every weekly report until it is ingested through `y2y` or removed from the group.
**Update reviews:** 1 Jan, 1 Apr, 1 Jul, 1 Oct (quarterly) · 1 Apr, 1 Oct (biannually) · 1 Apr (annually). For each dataset under "Updates due" in the reconcile report: `y2y snooze <id>`, or bring in the update (correction: edit the file + `y2y refresh <id>`; new edition: ingest it, then deprecate the old one).

> **Tip:** `y2y <command> --help` shows every option. First-time AGOL setup: `y2y agol-sync login` then `y2y agol-sync init-categories` (see reference doc §5).
