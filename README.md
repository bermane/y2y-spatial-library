# Y2Y Spatial Data Library

Authoritative source for finalized spatial datasets used by the Yellowstone to
Yukon Conservation Initiative (Y2Y).

**Docs:** new operator on Windows → start with
[ONBOARDING_WINDOWS.md](ONBOARDING_WINDOWS.md). Everyday commands →
[CHEATSHEET.html](CHEATSHEET.html); full reference →
[COMMAND_REFERENCE.html](COMMAND_REFERENCE.html); design →
[DESIGN.md](DESIGN.md); operating/sync rules → [DEPLOYMENT.md](DEPLOYMENT.md).

## Who this is for

Primary user today: the Y2Y data steward. Eventually, Y2Y conservation and
science staff will consume datasets from here and publish select layers to
ArcGIS Online (AGOL). Everything in `library/` is considered finalized —
work-in-progress data lives elsewhere.

## The two-concerns pattern

This repository is split into two strictly separated concerns:

| Concern        | Directory    | Rule                                                    |
| -------------- | ------------ | ------------------------------------------------------- |
| **Data**       | `library/`   | Canonical spatial datasets. Never mutated by hand.      |
| **Tooling**    | `pipeline/`  | Python package that ingests, inventories, reconciles.   |

`library/spatial/` is organized by taxonomy (see below) and holds the
canonical files. The catalogue, `inventory/inventory.db` (SQLite), is the
source of truth for *metadata and history*; `inventory/inventory.xlsx` is a
read-only view regenerated from it. ArcGIS Online is downstream. See
[DESIGN.md](DESIGN.md) for the full rationale.

On the steward's machine the code and the data are in different places: the
code is a local clone, and the data root (`library/`, `inventory/`, `queue/`,
`reports/`) is a SharePoint folder selected with `Y2Y_ROOT` or `--root`. See
[DEPLOYMENT.md](DEPLOYMENT.md).

Supporting directories:

- `queue/` — staging for new data (`incoming/` → `processing/` → `archived/`
  or `rejected/`)
- `inventory/` — `inventory.db` (the catalogue and its append-only changelog)
  and `inventory.xlsx` (generated view)
- `reports/` — timestamped reconciliation reports
- `tests/` — tests for the `pipeline` package

## Using the queue

Ingestion is **three-phase**: a lenient scan accepts any source from
the allow-list and generates a review sheet; the steward fills in
metadata and transformation declarations; an approve step transforms
the source into canonical form, validates, and promotes.

The pipeline does the conversion work — reformat, reproject,
recompress — so finalised data can arrive in any allow-listed format
(Shapefile, GeoPackage, GeoJSON, KML/KMZ, single-band GeoTIFF). The
canonical form in `library/` is always GeoPackage or Cloud Optimized
GeoTIFF in `ESRI:102008`. Phase A supports single-layer / single-band
sources only; multi-layer sources (FGDB, multi-layer GPKG) need to be
extracted with `ogr2ogr` first.

1. Drop datasets into `queue/incoming/`. Shapefile bundles
   (`.shp + .shx + .dbf + …`) all stay together.

2. **Phase 1 — scan:**

   ```
   y2y ingest
   ```

   Each accepted source bundle is moved into its own
   `queue/processing/<dataset_id>/` subdirectory; multi-layer or
   multi-band sources go to `queue/rejected/` with a `.rejected.yaml`
   sidecar; unrecognised extensions are skipped silently.
   Source provenance (`source_format`, `source_filename`, `source_crs`)
   is captured into `queue/processing/pending.xlsx`. **No format / CRS
   / naming validation runs here** — those rules describe the canonical
   *output* and run in Phase 3.

3. **Steward review:** open `pending.xlsx` and fill in:

   - **Extrinsic metadata** (required): `title` (AGOL display title),
     `summary`, `description`, `tags` (or `NA` for none), `terms_of_use`,
     `acknowledgements`, `data_steward`. Versioning is handled via
     `target_filename` (e.g. `streams_2024.gpkg`); originating-org info
     belongs in `acknowledgements`; sharing/license terms in
     `terms_of_use`.
   - **Transformation declarations**:
     - `target_filename` — auto-proposed (slugified source stem with
       canonical extension); overridable.
     - `classification` — auto-set to `vector` for vector sources;
       for raster, the steward declares `continuous` or `categorical`.
       Drives reprojection resampling and TIFF predictor.

   Sources that arrive without a valid CRS (e.g. a Shapefile missing
   its `.prj`) are **rejected at scan** — fix the source CRS
   (`gdal_edit -a_srs …` or QGIS) before re-dropping.
   - **Auto-filled overrides**: confirm or correct `category` (a guess
     from the file name, often empty), `subcategory`, `status`,
     `agol_format`, `authoritative`.

   Flip `ready` to `TRUE` on rows that are fully complete.

4. **Phase 3 — approve:**

   ```
   y2y ingest --approve
   ```

   For each ready row: pre-validate declarations → run the
   transformation (vector → GPKG, raster → COG, both reprojected to
   ESRI:102008) → run strict canonical validators on the result →
   compute the intrinsic snapshot (checksum, size, mtime, bbox) on the
   transformed file → promote to
   `library/spatial/<Category>/[<Subcategory>/]` → append to inventory
   and changelog → archive the source bundle to
   `queue/archived/<dataset_id>/` → publish to AGOL when signed in (see
   "Publishing to AGOL"). Failing rows have their `ready`
   flag reset and a `_validation_error` populated.

See [DESIGN.md §8](DESIGN.md) for the full rationale, including why a
review spreadsheet instead of a CLI prompt.

Manual drops directly into `library/` will surface as **orphans** on the next
reconciliation run. Don't do that.

## Editing, moving, and removing datasets

Once a dataset is in `library/`, four commands handle its lifecycle.
Each appends a matching entry to the changelog (a table in
`inventory.db`, shown as a tab in `inventory.xlsx`); the actor is
`$USER` by default and can be overridden with `--actor "Full Name"`.

```
y2y update <dataset_id> --set <field>=<value> [--set …]
y2y rename <dataset_id> <new-library-relative-path>
y2y tombstone <dataset_id> [--reason "…"]
y2y refresh <dataset_id>
```

- **`update`** changes non-locked fields on a row — `title`,
  `classification`, `data_steward`, `summary`, `description`, `tags`,
  `terms_of_use`, `acknowledgements`, `agol_item_id`, `internal_notes`,
  `agol_format`, `authoritative`, `temporal_start`, `temporal_end`, plus
  `status` between `active` and `deprecated` (deprecating a published
  dataset removes its layer from AGOL unless the layer is still in use; the
  file and row stay). Locked columns
  (checksum, size, mtime, CRS, bbox, `dataset_id`, `file_path`,
  `category`, `subcategory`, `date_added`, `source_format`,
  `source_filename`, `source_crs`, `source_layer`) cannot be edited
  via `update` — they're either filesystem-derived, movement-bound,
  or part of the immutable source-provenance audit.
- **`rename`** moves a file within `library/` and updates its
  `file_path`, re-derives `category` and `subcategory` from the new
  path, and validates the new path against the naming convention and
  taxonomy. Use it for renames *and* for re-categorising a dataset.
- **`tombstone`** sets `status=tombstoned`, deletes the file from
  `library/`, removes its layer from AGOL, and retains the row as an
  audit record. Irreversible; prompts for confirmation.
- **`refresh`** re-stats the file in `library/` and updates the
  inventory's intrinsic snapshot (`checksum_sha256`, `size_bytes`,
  `mtime`, `library_crs`, `geographic_extent_bbox`) to match. Use after
  editing a library file in place. Validators gate the update:
  refresh refuses to record a state where the file has lost canonical
  compliance. Mostly redundant with reconcile's auto-apply (below) —
  use it when you want to update *one* row immediately rather than
  wait for the next reconcile.

## Reconciliation

Reconciliation detects drift between `library/` and the catalogue.
It is read-only by default and writes a timestamped markdown report
into `reports/`.

```
y2y reconcile                # fast: stat-only (size + mtime)
y2y reconcile --deep         # recompute SHA-256 for every file
y2y reconcile --fix-renames  # interactively confirm and apply detected renames
```

Findings fall into six categories:

| Category              | Meaning                                                                                              |
| --------------------- | ---------------------------------------------------------------------------------------------------- |
| **orphans**           | File in `library/` with no matching inventory row                                                    |
| **ghosts**            | Inventory row whose file is missing from disk                                                        |
| **drift**             | Path matches, content changed, **and** file is no longer canonical                                   |
| **schema violations** | File no longer satisfies format/CRS/naming, or `status=tombstoned` but file is still present         |
| **renames**           | (deep only) ghost+orphan pairs whose checksums match — the file was moved                            |
| **auto-resolved drift** | Path matches, content changed, **but** file is still canonical — snapshot auto-refreshed (informational) |

Reconcile mutates the inventory in two narrow cases (DESIGN.md §2):

- **Drift on canonical files** auto-applies via `lifecycle.refresh` —
  inventory's intrinsic snapshot updates to match the file. Logged to
  the changelog as a `refresh` entry. Pass `--no-apply-drift` to
  disable for a strict report-only run.
- **Renames** apply only with `--fix-renames`, which prompts
  `apply this rename? [y/N]` for each detected pair and applies
  confirmed ones via `lifecycle.rename`.

Other categories — orphans, ghosts (unpaired with orphans), schema
violations — surface for manual investigation; auto-fixing them is
deliberately not offered.

## Publishing to AGOL

The `y2y agol-sync` sub-group publishes catalogue datasets to the Y2Y
Conservation Atlas ArcGIS Online org and keeps catalogue ↔ AGOL state
reconciled. Full design in DESIGN.md §15.

### One-time setup

```
y2y agol-sync login              # interactive OAuth; caches ~/.arcgis/profile_y2y
y2y agol-sync init-categories    # writes the 10-category typology to the org
```

`Y2Y_AGOL_CLIENT_ID` must be set (OAuth client id; never committed).

### Publish target per dataset

Each row carries an `agol_format`, pre-filled at ingest and editable
via `y2y update <id> --set agol_format=...`:

| `agol_format`       | For        | AGOL result |
| ------------------- | ---------- | ----------- |
| `feature-layer`     | vectors    | Hosted Feature Layer (default for GPKG) |
| `imagery-layer`     | rasters    | Hosted Imagery Layer (default for GeoTIFF) |
| `vector-tile-layer` | vectors    | Vector Tile Layer — needs a steward-built VTPK (see below) |

### Everyday commands

```
y2y agol-sync status [--deep]            # sync_status distribution (+ AGOL timestamps)
y2y agol-sync push <id> [--dry-run]      # publish/update one row
y2y agol-sync push --all-dirty           # push every pending_push row
y2y agol-sync push --all-unpublished     # initial bulk publish of the backlog
y2y agol-sync reconcile [--dry-run]      # weekly bidirectional sync + report
y2y agol-sync pull <id> [--accept|--reject]   # resolve AGOL-side drift
y2y agol-sync unpublish <id>             # take an active dataset off AGOL, keep catalogue row
y2y agol-sync adopt <id>                 # bring a manually-published item under management
y2y agol-sync restyle <id>               # reset one layer to the default style
```

Newly published layers get a standard default style, set once on first
publish and never touched again; `y2y agol-sync restyle <id>` resets one
layer to it. Layers are visible at all zoom levels by default. Newly published feature layers allow organization members to
export the data, and a dataset whose `authoritative` column is `yes` gets
the "Authoritative" badge. The weekly reconcile also removes layers of
tombstoned datasets and of deprecated datasets that nothing uses, lists
deprecated layers due for a delete-or-snooze review, and audits the Y2Y Conservation Atlas
group (report only).

**Auto-sync is on by default.** Editing a published row
(`y2y update` / `rename` / `refresh`) or approving a new ingest marks
it `pending_push` and attempts an immediate best-effort push. AGOL
failures never block the catalogue write — the row just waits for the
next `reconcile` or `push --all-dirty`. Disable with
`Y2Y_AGOL_AUTO_PUSH=false`.

### Vector Tile Layers (manual VTPK)

The pipeline never runs arcpy. To publish a vector as a VTL:

1. Set `agol_format=vector-tile-layer` on the row.
2. In ArcGIS Pro: open the GPKG → Share As → Vector Tile Package →
   save as `<file_stem>.vtpk` (matching the GPKG stem).
3. Drop the `.vtpk` in `queue/incoming/` and run `y2y ingest` —
   it files the VTPK to `library/vtpk/`.
4. `y2y agol-sync push <id>`.

`y2y reconcile` flags VTL rows missing a VTPK, or whose VTPK is older
than the source GPKG.

### Weekly reconcile schedule

`y2y agol-sync reconcile` is meant to run weekly. Sample launchd
(macOS) and cron (Linux) configs are in DESIGN.md §15 — not
auto-installed. There is no Windows sample yet; the steward runs it by
hand, with OneDrive sync paused.

## Taxonomy

Ten top-level categories, drawn from `Spatial_Data_Typology.xlsx` (2026
mid-year revision — see migration 010). Disk folder names use underscores;
AGOL content categories use the Title Case display names.

| #  | Category                          | Directory                        | Contents |
| -- | --------------------------------- | -------------------------------- | -------- |
| 1  | Boundaries, Tenure & Governance   | `Boundaries_Tenure_Governance`   | Provinces, states, international boundary, management units, First Nations lands, municipal boundaries, population centers, census boundaries, congressional districts, constituencies, political boundaries, parks, wilderness, WMAs, conservation easements, IPCAs, private conservation lands and easements, national forests, tenure holders, stewardship agreements |
| 2  | Biodiversity & Ecosystems         | `Biodiversity_Ecosystems`        | Ecoregions, ecosystem classification, key biodiversity areas, ecological benchmarks, biophysical data, digital elevation models, LiDAR products, slope, aspect, hillshade |
| 3  | Climate Change                    | `Climate_Change`                 | Climate normals, projections, refugia, climate velocity, resilient landscapes, carbon stocks, fire regime, natural disturbance regime |
| 4  | Connectivity & Wildlife Movement  | `Connectivity_Wildlife_Movement` | Corridors, linkages, resistance/permeability surfaces, telemetry, movement models, barrier analysis |
| 5  | Species                           | `Species`                        | Distributions, habitat models, critical habitat, wildlife surveys, key ranges, range distribution, fish habitat, movement and presence data (GPS/telemetry) |
| 6  | Water                             | `Water`                          | Hydrology, watershed boundaries, aquatic connectivity, riparian areas, water quality |
| 7  | Land Cover, Land Use & Disturbance| `Land_Cover_Use_Disturbance`     | Land cover classification, change detection, NDVI/phenology, burn history, burn severity, insect/disease extent |
| 8  | Human Dimensions of Conservation  | `Human_Dimensions_Conservation`  | Governance research, community and stakeholder data, Indigenous-led research, public attitudes and perception surveys |
| 9  | Threats & Infrastructure          | `Threats_Infrastructure`         | Roads, railways, pipelines, utility corridors, resource extraction, development, cumulative effects, human footprint indices, barrier structures, trails |
| 10 | Demographics & Socioeconomic Data | `Demographics_Socioeconomic`     | Human population demographics, socioeconomic data |

### Species sub-categories

`library/spatial/Species/` is further subdivided. These come from the `SUB` block in
the typology file:

- `Caribou`
- `Elk`
- `Goat`
- `Grizzly_Bear`
- `Multi_Species`
- `Wolverine`
- `Other` — catch-all for species that don't fit the named taxa (e.g. fish, birds, single-species datasets outside the core ungulate/bear/wolverine set).

## Inventory schema

`inventory/inventory.xlsx` is generated automatically — it doesn't exist
until the first dataset is approved through `y2y ingest --approve`, at
which point a row appears for it. The schema (column groupings, types,
which fields are locked vs. overridable vs. required) is defined in
[DESIGN.md §7](DESIGN.md). Each row is appended in place; no row is
ever deleted (use `tombstone` for soft delete, which keeps the row).

## Python environment

Dependencies are declared in `pyproject.toml`. Requires Python 3.11 to
3.13; 3.13 is recommended. Python 3.14 does not work yet, because fiona
has no build for it. On Windows, use `scripts/setup_windows.ps1` (see
[ONBOARDING_WINDOWS.md](ONBOARDING_WINDOWS.md)), which installs the
tested versions pinned in `constraints-windows.txt`. On macOS or Linux:

```
python3.13 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

Run tests with `pytest`; run the CLI with `y2y` (or `python -m pipeline`).

## Status

Version 0.9.x is the pilot on the steward's machine; 1.0.0 is reserved
for the February 2027 launch to Y2Y staff. See
[CHANGELOG.md](CHANGELOG.md). Ingestion, the post-ingest lifecycle,
reconciliation and the ArcGIS Online sync are implemented and covered by
about 500 tests. Format validators enforce the canonical-format rules in
DESIGN.md §9 (GeoPackage in `ESRI:102008` for vector; Cloud Optimized
GeoTIFF in `ESRI:102008` with ZSTD + 512×512 blocks + overviews +
NoData for raster).
