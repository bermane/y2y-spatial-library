# Y2Y Spatial Library — Windows Onboarding (for Brynn)

This gets the pipeline installed and running on a Windows machine, connects it
to ArcGIS Online (AGOL), and walks through publishing your first layer. Follow it top to bottom.

- **Quick daily reference:** `CHEATSHEET.html` (open in a browser).
- **Every command + option:** `COMMAND_REFERENCE.html`.
- **Operating rules (important — SharePoint/OneDrive):** `DEPLOYMENT.md`.

Commands are PowerShell. Run PowerShell from the **Start menu → "Windows
PowerShell"**. `>` marks a line you type.

---

## 1. Install the prerequisites (one time)

The quickest way to install Python and Git is **winget**, the installer built
into Windows 10 and 11. Check that it is there:

```powershell
> winget --version
```

It should print a version such as `v1.x`. The first time you use winget it may
ask you to agree to its source terms: answer `Y`. Windows may also show a
"Do you want to allow this app to make changes" prompt during an install:
answer Yes. If `winget` is not recognized, use the manual installers given
under each item instead.

1. **Python 3.13**
   ```powershell
   > winget install --id Python.Python.3.13 -e --architecture x64
   ```
   Then **close PowerShell and open a new window** (an open window does not
   see newly installed programs) and verify:
   ```powershell
   > py -3.13 --version
   > py -3.13 -c "import platform; print(platform.machine())"
   ```
   Should print `Python 3.13.x`, then `AMD64`. (Python 3.12 also works. **Do not use 3.14 or
   newer** — one of the mapping libraries has no build for it yet, and the
   install fails.)

   *Manual install, if winget is not available:* go to
   https://www.python.org/downloads/windows/ , find the newest **Python 3.13**
   release that lists files, and download **"Windows installer (64-bit)"**.
   Do not use the ARM64 or 32-bit installer, even on an ARM laptop: one of the
   mapping libraries only has a 64-bit x64 build for Windows. During install,
   **tick "Add python.exe to PATH."** Do not take the large download button
   at the top of python.org: it offers a newer Python that does not work here.

2. **Git**
   ```powershell
   > winget install --id Git.Git -e
   ```
   Open a **new** PowerShell window afterwards and verify:
   ```powershell
   > git --version
   ```
   Should print `git version 2.x`. If PowerShell says `git` is not recognized,
   close and reopen PowerShell.

   *Manual install, if winget is not available:* download the installer from
   https://git-scm.com/download/win and accept the defaults, keeping the
   "Git from the command line" option.
   *(Or install **GitHub Desktop** — https://desktop.github.com — if you prefer
   clicking "Clone" over typing git commands. Either works for getting the
   code.)* With GitHub Desktop alone, `git --version` is expected to fail, and
   the setup and update scripts need Git itself to fetch releases, so install
   Git as well.

3. **ArcGIS Pro** — you already have it. It is **not** needed to run this
   pipeline; you only use it separately to build a `.vtpk` when a layer is
   published as a *vector tile layer* (rare). Keep it out of this workflow.

4. **Microsoft Visual C++ Redistributable (x64)** — only if the machine does
   **not** have ArcGIS Pro (Pro installs it). The ArcGIS Online library needs
   it; without it the install finishes but `y2y` fails with a "DLL load
   failed" error. Install it with:
   ```powershell
   > winget install --id Microsoft.VCRedist.2015+.x64 -e
   ```
   If winget says it is already installed, there is nothing else to do.
   *Manual install:* download and run
   https://aka.ms/vs/17/release/vc_redist.x64.exe (accept defaults).

---

## 2. Get the code (on a LOCAL path, not SharePoint)

The **code** lives on a short local path; the **data** (library + catalogue)
lives in SharePoint (set up in §3b). Keeping the code — and especially its
`.venv` — out of SharePoint avoids two real problems: Windows' 260-character
path limit (a long SharePoint path + a deep `.venv` breaks installs) and
syncing hundreds of MB of machine-specific files into the shared library.

The repository is public, so no login is needed.

**With Git (PowerShell):**
```powershell
> mkdir C:\Y2Y
> cd C:\Y2Y
> git clone https://github.com/earthlineanalytics/y2y-spatial-library.git
> cd y2y-spatial-library
```

**Or with GitHub Desktop:** *File → Clone repository →* paste the URL, and set
the **Local path** to `C:\Y2Y` (not a OneDrive/SharePoint folder).

> If you previously cloned into a SharePoint folder, delete that copy — the
> code should not live there.

---

## 3. Install the pipeline

**Step 1. Allow PowerShell to run local scripts** (one time per Windows
account). A fresh Windows install blocks all scripts, which stops the
`Activate.ps1` step below:

```powershell
> Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

Answer `Y` if asked. It changes the setting for your account only and needs
no administrator rights.

**Step 2. Run the setup script** from inside `C:\Y2Y\y2y-spatial-library`:

```powershell
> powershell -ExecutionPolicy Bypass -File .\scripts\setup_windows.ps1
```

It first switches the code to the **latest release** (the newest `vX.Y.Z` tag
on GitHub), so you never install work in progress. It then creates an isolated
environment (`.venv`) and installs everything, at the
tested package versions pinned in `constraints-windows.txt`. It then runs smoke
tests — you should see `OK: all core imports succeeded` — and the full test
suite, which takes a couple of minutes, uses temporary folders only, and never
touches your data or ArcGIS Online. It should end with
`Setup complete - all tests passed`. If it reports failed tests instead, stop
and send the output to Ethan. (First run downloads a few hundred MB; give it
several minutes.)

**Step 3. Activate the environment** (do this in each new PowerShell window
before running `y2y`):
```powershell
> .\.venv\Scripts\Activate.ps1
> y2y --help
```

> If activation still says "running scripts is disabled on this system", Step 1
> was skipped or did not take: run it again, then check with
> `Get-ExecutionPolicy -Scope CurrentUser` (should print `RemoteSigned`).

---

## 3b. Set up the data folder (in SharePoint)

The **data** — the `library/` files, the `inventory/` catalogue, and the
`queue/` — lives in your SharePoint folder so the library is shared with the
team. The pipeline reaches it via a `--root` pointer, so the local code and the
SharePoint data stay cleanly separated.

From inside `C:\Y2Y\y2y-spatial-library`, scaffold the data folder once (point
it at your SharePoint library location):

```powershell
> powershell -ExecutionPolicy Bypass -File .\scripts\new_data_root.ps1 `
    -DataRoot "C:\Users\<you>\OneDrive - ...\Y2Y_Spatial_Library"
```

That creates `library/` (with the category folders), `queue/`, `inventory/`,
and `reports/` at that path. You drop source files into its `queue\incoming\`,
and the catalogue (`inventory\inventory.db`) is created there the first time
you approve a dataset.

**Set the data folder once so you never retype it.** The pipeline reads a
`Y2Y_ROOT` environment variable as its default data root. Set it as a permanent
User variable via **Start → "Edit environment variables for your account" →
New…**, name `Y2Y_ROOT`, value = the same SharePoint path you used above. Reopen
PowerShell afterward. From then on, every `y2y` command uses it automatically —
no `--root`, no path retyping.

> **The one sync rule:** the live `inventory.db` sits in SharePoint, so
> **pause OneDrive/SharePoint sync while running `y2y` commands** and resume
> after (system tray → OneDrive → gear → *Pause syncing*). The `library/` files
> themselves are static after ingest and sync fine. Full rationale in
> `DEPLOYMENT.md`.

---

## 4. Connect to AGOL

You publish to **your own** login in the shared Y2Y Conservation Atlas org. This
uses named-user OAuth: a registered **OAuth application** (identified by a
"client id") is the conduit, and *you* are the identity that signs in.

### 4a. Register your own OAuth application (one time, ~5 minutes)

You want an app **you own**, so the integration doesn't depend on anyone else's
account. In ArcGIS Online (signed in as yourself):

1. **Content → New item → Developer credentials.**
   *(Older orgs: **New item → Application**, then open its Settings.)*
2. Choose **OAuth 2.0**.
3. Add a **Redirect URL** of exactly:
   ```
   urn:ietf:wg:oauth:2.0:oob
   ```
   This is the critical setting — it's the "out-of-band" redirect the Python
   login flow uses. Without it, `login` fails.
4. Save, then copy the **Client ID** (also called App ID) — a short string like
   `aB3xY…`.

> If Ethan hands you a client id instead, you can use that to get started — but
> registering your own (above) is the durable choice, since a client id tied to
> someone else's account breaks if that account is ever removed.

### 4b. Set the client id + log in

1. Set the client id from step 4a. For the current window:
   ```powershell
   > $env:Y2Y_AGOL_CLIENT_ID = "PASTE_YOUR_CLIENT_ID_HERE"
   ```
   To make it permanent (so you don't retype it every session), set a User
   environment variable named `Y2Y_AGOL_CLIENT_ID` via **Start → "Edit
   environment variables for your account"**, then reopen PowerShell.

2. Log in (opens a browser once; sign in as **yourself**, then paste the code
   back into PowerShell):
   ```powershell
   > y2y agol-sync login
   ```

3. Confirm it worked:
   ```powershell
   > python -c "from pipeline import agol_config, agol_sync; g=agol_sync.get_gis(agol_config.load_config()); print('OK, logged in as', g.users.me.username)"
   ```
   Should print your username with no browser popping up.

> **AGOL org categories.** The org's category schema must match the current
> typology (10 categories; see README "Taxonomy"). This is set **once, org-wide**
> by someone with org-admin rights:
> ```powershell
> > y2y agol-sync init-categories --dry-run   # preview the changes
> > y2y agol-sync init-categories             # apply
> ```
> If Ethan (or another admin) has already run it for the current typology, you
> do **not** need to — check with him first. Re-running is only needed when the
> typology itself changes.

> **Authoritative badge.** Each push marks the ArcGIS Online item
> "Authoritative" when the dataset's `authoritative` column is `yes`. Your
> account needs to be an administrator, or have a role with the privilege to
> mark content as authoritative. If it does not, the push still works, the
> badge is skipped, and a note starting with `[agol]` appears in the dataset's
> `internal_notes`. Tell Ethan if you see that note.

---

## 5. Your first ingest (the tutorial)

**Each work session:** activate the local venv, then **pause OneDrive sync**
before running commands. (With `Y2Y_ROOT` set from §3b, `y2y` already knows where
the data lives — no path to type.)

```powershell
C:\Y2Y\y2y-spatial-library\.venv\Scripts\Activate.ps1
# pause OneDrive sync now: system tray -> OneDrive -> gear -> Pause syncing
```

The catalogue starts empty. Each layer goes **scan → review → approve**, and
approving publishes it. For your very first run, use a small throwaway file and
give it a title like `TEST - delete me`, because it will be visible to the
organization until you remove it in step 6.

1. **Drop a source file** into the data folder's `queue\incoming\`. Accepted:
   Shapefile (all its parts together), GeoPackage, GeoJSON, KML/KMZ, and
   single-band GeoTIFF. A file with several layers (a file geodatabase, a
   multi-layer GeoPackage) or no coordinate system is rejected, with the
   reason written next to it in `queue\rejected\`.

2. **Scan** — the pipeline inspects it and stages a review sheet:
   ```powershell
   y2y ingest
   ```

3. **Review** — open the sheet, fill the metadata, mark it ready:
   ```powershell
   start C:\Y2Y\y2y-spatial-library\pending\pending.xlsx
   ```
   - The sheet is in the software folder, not in the SharePoint folder, so
     Excel can always save it. `y2y ingest` prints where it is.
   - The header colours tell you what to touch: **blue** and **orange** columns
     are yours to fill (blue ones are published to ArcGIS Online), **grey** and
     **mauve** columns are filled automatically. A lighter shade means
     optional. The `legend` tab in the sheet explains them.
   - Fill: `title` (pre-filled with the file name, so rewrite it into a proper
     title), `summary`, `description`, `tags` (semicolon-separated, or `NA` if
     the dataset should have no tags), `terms_of_use`, `acknowledgements`,
     `data_steward`.
   - `category` is guessed from the file name and is often empty. It must be
     exactly one of:
     `Boundaries, Tenure & Governance` · `Biodiversity & Ecosystems` ·
     `Climate Change` · `Connectivity & Wildlife Movement` · `Species` ·
     `Water` · `Land Cover, Land Use & Disturbance` ·
     `Human Dimensions of Conservation` · `Threats & Infrastructure` ·
     `Demographics & Socioeconomic Data`.
     For `Species` only, also fill `subcategory`: `Caribou`, `Elk`, `Goat`,
     `Grizzly Bear`, `Multi-Species`, `Wolverine` or `Other`.
   - For a raster (`.tif`), fill `classification`: `continuous` (elevation, a
     habitat score) or `categorical` (land cover classes). Vectors are
     pre-filled.
   - `agol_format`, `authoritative`, `target_filename` and `status` are
     pre-filled; adjust if needed. Leave `agol_item_id` empty.
   - For a vector, think about `agol_format`. Keep `feature-layer` when staff
     need to query, filter, edit or download the data. Consider
     `vector-tile-layer` for a backdrop or context layer, or a large layer
     that is mostly just viewed: feature layers cost far more ArcGIS Online
     credits to store than tiles. The grey `source_size_mb` column shows the
     file size. About 100 MB is a good point to start weighing it, but it
     is not a hard rule and depends on the layer.
   - Set **`ready` = TRUE**.
   - **Save and CLOSE Excel** (approve fails if the file is still open).

4. **Approve** — validate, file into the library and catalogue, and publish:
   ```powershell
   y2y ingest --approve
   ```
   If a row fails, its `ready` goes back to FALSE and the `_validation_error`
   column says why. Fix it, set `ready` to TRUE and approve again.
   If it says it removed leftover rows, that is fine: those datasets were
   already in the library.

   Because you are signed in to ArcGIS Online, approving also **publishes the
   layer straight away**, shared with the organization and the Y2Y
   Conservation Atlas group. The command does not print the result of that
   publish, so check it:
   ```powershell
   y2y agol-sync status
   ```
   `clean` means it is published. `unpublished` means the publish did not go
   through; run the push yourself to see why (next step).

5. **Find the dataset's ID, and push by hand when needed.** Every dataset has
   an ID like `ds_01ABC...`. Look it up in the `dataset_id` column of
   `inventory\inventory.xlsx` in the data folder (a view of the catalogue,
   rewritten after each command; close it before running `y2y`). To change
   values through this sheet, see §8.
   ```powershell
   start "$env:Y2Y_ROOT\inventory\inventory.xlsx"
   y2y agol-sync push <dataset_id> --dry-run   # preview
   y2y agol-sync push <dataset_id>             # publish, or show the error
   ```
   Then open the item in ArcGIS Online and confirm:
   - it is in your content, in the right category folder, with a thumbnail;
   - it is shared with the organization and the Y2Y Conservation Atlas group;
   - it shows the **Authoritative** badge (when `authoritative` is `yes`);
   - for a feature layer, **Settings → "Allow others to export to different
     formats"** is ticked. (Vector tile and imagery layers are view-only.)
   - opened in Map Viewer, it draws in the standard default style: polygons
     as an outline with no fill, lines and points in the colour of the
     dataset's category, rasters 30% transparent. No zoom limits are set, so
     vector layers stay visible at every zoom level.
   - a raster is published as a tiled imagery layer. It can stop drawing
     when you zoom very far out, most noticeably for a raster that covers a
     small area; that is expected, so zoom back in before deciding the layer
     is broken.

   The default style is set once, when the layer is first published. You can
   restyle a layer in Map Viewer and save it; later pushes keep your change.
   To put a layer back on the default style, run
   `y2y agol-sync restyle <dataset_id>` (it asks first, and saves the style it
   replaces into `reports\`). A restyle does not make the next
   `y2y reconcile` flag the layer as changed on ArcGIS Online.

   If the badge is missing, see the Authoritative note in §4.

6. **Remove the test layer.** Retiring a dataset takes its layer off ArcGIS
   Online:
   ```powershell
   y2y update <dataset_id> --set status=deprecated
   ```
   It warns you, asks you to confirm, then permanently deletes the layer from
   ArcGIS Online. An authoritative layer has delete protection turned on in
   ArcGIS Online; the command turns it off for you before deleting. The
   library file and the catalogue row are kept. Check that
   the item is gone from your content. To also erase the test file from the
   library, run `y2y tombstone <dataset_id> --reason "install test"` (this
   cannot be undone; the catalogue row stays as a record).

> **Later edits publish themselves too.** `y2y update`, `y2y rename` and
> `y2y refresh` on a published dataset push the change to ArcGIS Online right
> away. If ArcGIS Online cannot be reached, the catalogue change still
> succeeds and the weekly reconcile (§7) catches up.

> `y2y` uses `Y2Y_ROOT` automatically. To override for a one-off (e.g. testing
> against a different folder), pass `--root "C:\some\other\path"`.

---

## 6. Getting updates from Ethan

Ethan publishes each update as a numbered **release** on GitHub (`v0.9.1`,
`v0.9.2`, ...) and tells you when one is out. You only ever install releases:
work that is on GitHub but not yet released is never installed. Your **library
files are never touched** by an update (they live outside git). The catalogue
is only changed when a release needs it, after a backup (see below).

- **Install the latest release.** From inside `C:\Y2Y\y2y-spatial-library`,
  with OneDrive sync paused and no `y2y` command running:
  ```powershell
  > powershell -ExecutionPolicy Bypass -File .\scripts\update_windows.ps1
  ```
  The script fetches the releases, switches the code to the newest one,
  updates the dependencies if that release changed them, and prints the
  version now installed. Running it when there is nothing new is harmless.

  As its last step it brings your **catalogue** up to date, if the new
  release changed how the catalogue is laid out. You do nothing: it first
  saves a copy of `inventory.db` in `C:\Y2Y\y2y-spatial-library\backups`,
  then prints `catalogue updated` with what it applied. If it prints an
  error instead, stop, do not run `y2y` commands, and send the message to
  Ethan. Your catalogue was backed up before any change.

- **Do not use `git pull` or GitHub Desktop's Fetch/Pull to update.** They
  would bring in unreleased work. The script is the only update step. If git
  or GitHub Desktop says `HEAD detached at v0.9.1`, that is expected: it means
  the folder holds exactly that release.

- **Go back to an earlier release** (only if Ethan asks):
  ```powershell
  > powershell -ExecutionPolicy Bypass -File .\scripts\update_windows.ps1 -Version v0.9.0
  ```

- **Check which version you are on** (do this after every update, and quote it
  when you report a problem to Ethan):
  ```powershell
  > y2y --version
  ```
  It should match the release the update script reported and the newest entry
  in `CHANGELOG.md`, which also lists what changed in each release.

### One time only: going from 0.9.0 to 0.9.1

The update script that came with 0.9.0 is an older one, so this first update
takes **two runs** of the same line. From inside `C:\Y2Y\y2y-spatial-library`,
with OneDrive sync paused, Excel closed and no `y2y` command running:

1. Run the update script:
   ```powershell
   > powershell -ExecutionPolicy Bypass -File .\scripts\update_windows.ps1
   ```
   This is still the old script. It brings in the new code, which includes the
   new script, and ends with `Update complete`.

2. Run the same line again. This time it is the new script. It should say the
   code is at release `v0.9.1`, print version `0.9.1`, and finish with
   `catalogue updated: applied migration(s) ...` followed by the place where
   it saved a backup of your catalogue. Your catalogue now has the new
   columns, and `inventory.xlsx` has been rewritten to show them.

3. Check the version:
   ```powershell
   > y2y --version
   ```
   It should print `0.9.1`. If any step prints an error instead, stop and send
   the message to Ethan.

From now on an update is a single run, as described above. After this update:

- Every dataset already in the library has `update_frequency` = `NA`. Fill
  it in for the datasets that get new versions from their provider (§8).
- The weekly check is now one command, `y2y reconcile` (§7).
  `y2y agol-sync reconcile` no longer exists.
- Layers that another organisation hosts can be added without downloading
  them (§9).

---

## 7. Weekly routine and operating rules (read `DEPLOYMENT.md`)

**Once a week**, with OneDrive sync paused:

```powershell
y2y reconcile
```

That one command is the whole weekly check. It saves a copy of the catalogue,
compares the catalogue with the files in the library, retries anything that
did not publish, flags layers that were edited on ArcGIS Online, removes
layers of retired datasets, audits the Y2Y Conservation Atlas group, and lists
the datasets due for an update. It writes ONE report into the data folder's
`reports\`. Open it and read **"Needs your attention"** at the top; if that
says "Nothing", you are done. There is no scheduled task for this on Windows
yet, so run it by hand.

The command checks the ArcGIS Online connection first. If it is not working,
the command stops and changes nothing. Check the internet, run
`y2y agol-sync login`, then run `y2y reconcile` again. If ArcGIS Online
itself is down and you still want the other checks, run
`y2y reconcile --local`, and run the full `y2y reconcile` once it is back.

**The Atlas group.** Everything in the Y2Y Conservation Atlas group must come
from the catalogue. The only exception is web maps (the Atlas template maps).
A layer that someone added to the group by hand is listed in every weekly
report until you either ingest it through `y2y` or remove it from the group;
there is no way to mark it as accepted. The web maps themselves are not
listed. On a new install the audit lists every layer already in the group
this way; that is expected. One of them is
**"Y2Y Region Boundary (2013)"**, which you own and which an earlier version
of this pipeline published in July 2026. Your new catalogue does not know
about it, so leave it alone until Ethan and you decide whether to adopt or
replace it. If a catalogue dataset is ever missing from the group, the weekly
check shares it to the group for you and says so in the report.

The first `y2y reconcile` after the 0.9.1 update is the first time this audit
runs on your library, so expect a longer "Needs your attention" list that
once. A layer that came from another organisation and was added to the group
directly, such as a provincial government layer, is listed there. The fix for
that kind of layer is to add it as an external layer (§9) and then remove the
provider's own item from the group.

The report also has **"Updates due"**. Datasets with an
`update_frequency` are reviewed on fixed dates: 1 January, 1 April, 1 July and
1 October for `quarterly`, 1 April and 1 October for `biannually`, and 1 April
for `annually`. From each date on, the report lists the datasets to review.
For each one, check whether the provider has newer data. If not, run
`y2y snooze <id>` and it comes back at its next review date. If so, bring the
update in: for a correction, edit the library file and run `y2y refresh <id>`;
for a new edition, ingest it as a new dataset and deprecate the old one.

The catalogue is a live SQLite database. To keep it safe:

- **Pause OneDrive/SharePoint sync while running `y2y` commands**, resume after.
  Never let the live `inventory.db` sync mid-write.
- **One machine only** operates the catalogue.
- **Sync is not backup.** Every `y2y reconcile` saves a dated copy of
  `inventory.db` to `C:\Y2Y\y2y-spatial-library\backups`, outside the synced
  folder, and keeps the newest 8. You do not need to do anything. If the
  catalogue is ever damaged, tell Ethan before copying anything back.

Full rationale is in `DEPLOYMENT.md`.

---

## 8. Changing datasets that are already in the library

To change one field on one dataset, use `y2y update`:

```powershell
y2y update <dataset_id> --set summary="New summary text"
```

To change **many datasets at once**, edit the catalogue spreadsheet in Excel
and let `y2y apply-edits` bring your edits into the catalogue. This is also
how you fill a column that a new release added, such as `update_frequency`
in 0.9.1.

1. Start the session as usual: activate the environment and pause OneDrive
   sync.

2. Open the sheet:
   ```powershell
   start "$env:Y2Y_ROOT\inventory\inventory.xlsx"
   ```

3. Edit cells in the **blue** and **orange** columns only. Columns with fixed
   values (`update_frequency`, `status`, `authoritative`, `agol_format`,
   `classification`) have a dropdown. Fill-down and copy and paste work, and
   you can sort and filter the sheet freely. Do not add or delete rows, and
   leave the **grey** and **mauve** columns alone: the pipeline fills those,
   and anything typed there is ignored.

4. **Save and close Excel.**

5. Bring the edits in:
   ```powershell
   y2y apply-edits
   ```
   It lists every change (dataset, field, old value, new value) and asks
   `Apply N change(s) to M dataset(s)?`. Read the list. Type `y` to apply, or
   press Enter to cancel. Nothing is written until you answer `y`.

6. Open the sheet again to check. It has been rewritten from the catalogue,
   so it shows what the catalogue now holds.

To see the list without being asked anything, run `y2y apply-edits --dry-run`.

**Filling `update_frequency` after the 0.9.1 update.** Every dataset that was
already in the library has `NA`, meaning no updates are expected. For each
dataset whose provider releases new versions, pick `quarterly`, `biannually`
or `annually` from the dropdown. Leave the rest as `NA`. You do not fill
`next_update_due`: the pipeline sets it to the next review date for that
frequency (§7) when you apply the edits. Set in December 2026, a `quarterly`
dataset first comes up on 1 January 2027, and a `biannually` or `annually`
dataset on 1 April 2027. The other new columns, `source_url` and
`agol_removal_review_date`, are also filled by the pipeline.

Good to know:

- **All or nothing.** If one cell holds a value that is not allowed, the
  command lists the problems and changes nothing. Fix those cells and run it
  again.
- **A backup comes first.** The catalogue is copied to
  `C:\Y2Y\y2y-spatial-library\backups` before the edits go in.
- **ArcGIS Online.** An edit to a blue column is published to ArcGIS Online
  straight away, as with `y2y update`. An edit to an orange column, including
  `update_frequency`, stays in the catalogue. Setting `status` to
  `deprecated` takes the layer off ArcGIS Online unless it is still in use;
  the command spells that out before it asks.
- **Edits you have not applied yet are kept.** While the sheet holds edits
  that were never applied, other `y2y` commands do not overwrite it. They say
  `inventory.xlsx was not refreshed`, and the sheet catches up at your next
  `y2y apply-edits`. To throw the edits away instead, run
  `y2y export-xlsx --discard-edits`.
- **"Written by an older version of y2y".** If `y2y apply-edits` says this
  about the sheet, run `y2y export-xlsx`, then make your edits in the fresh
  sheet.
- **Conflict.** If a value was changed by a command after the sheet was
  written and you edited the same cell, your edit is listed as a conflict
  and left out. Redo it in the refreshed sheet if you still want it.
- **Category and file name.** The folder a file sits in follows its
  category, so `category` and `subcategory` of a file dataset are changed
  with `y2y rename`, not in the sheet. Datasets are added with `y2y ingest`
  and removed with `y2y tombstone`.

---

## 9. Layers hosted by another organisation (external layers)

Some layers are better left where they are, for example a provincial
government map service that the province keeps current. You can add such a
layer to the catalogue and the Atlas without downloading it. The data keeps
streaming from the provider, so it uses no ArcGIS Online storage credits.
Y2Y gets its own catalogue row and its own ArcGIS Online item, with our
title, tags, category and terms of use.

```powershell
notepad "$env:Y2Y_ROOT\queue\incoming\external_layers.txt"
y2y ingest
start C:\Y2Y\y2y-spatial-library\pending\pending.xlsx
y2y ingest --approve
```

- Save the addresses, one per line, in the text file `external_layers.txt`
  in `queue\incoming\`, then run `y2y ingest`. Like every ingestion, it
  goes through the ingestion folder.
- The address is the service URL shown under "URL" on the provider's ArcGIS
  Online item page. It ends in `FeatureServer`, `MapServer`, `ImageServer`
  or `VectorTileServer`, sometimes followed by a layer number. Only public
  services work.
- For a BC government layer you can paste the WMS link from the BC Data
  Catalogue instead. `y2y ingest` converts it to the ArcGIS address and
  says so in the row's `notes` column.
- An address that could not be added stays in the file, and `y2y ingest`
  prints the reason.
- In the review sheet, fill the row as for a file and put the provider's
  licence in `terms_of_use`. Leave `agol_format` (`external-layer`),
  `source_url` and `target_filename` as they are. Set `ready` to TRUE, save
  and close Excel, then approve.
- If the provider's own item is in the Atlas group, remove it from the group
  by hand afterwards so staff see one copy. The weekly report points it out.
- From then on it behaves like any other dataset, including
  `update_frequency`. When it is due for an update, look at the provider's
  layer, then run `y2y refresh <dataset_id>`. The weekly check also tells
  you if the provider's service stops answering.

Full detail is in `COMMAND_REFERENCE.html` under "External layers".

---

## 10. Formatting a description

A dataset's description can have paragraphs, bold titles, lists and links on
ArcGIS Online. There are two ways to do it. Use whichever you prefer.

**A. Style it on ArcGIS Online, then bring it back.**

1. Open the layer's item page on ArcGIS Online and edit the description
   there.
2. Start a session as usual (activate the environment, pause OneDrive sync)
   and run:
   ```powershell
   y2y agol-sync pull <dataset_id> --accept
   ```
   It lists what it will take from ArcGIS Online and asks before doing it.
   Type `y`.

   If you styled several layers, the weekly `y2y reconcile` lists them, and
   this takes them all in one go:
   ```powershell
   y2y agol-sync pull --all-pending --accept
   ```

The catalogue keeps paragraphs, line breaks, bold, italic, lists and links.
A heading becomes a bold line. Colour, font size, underline, alignment,
images and tables are not kept: the command lists them first and, when you
answer `y`, removes them from ArcGIS Online too. Your words are never
removed.

**B. Type it in the spreadsheet.** In the `description` cell:

| To get        | Type                               |
| ------------- | ---------------------------------- |
| New paragraph | a blank line (Alt+Enter twice)     |
| Bold          | `**text**`                         |
| Italic        | `*text*`                           |
| A list        | lines starting with `- ` or `1. `  |
| A link        | `[label](https://...)`             |

If the description starts with a list, use `* ` for the list lines: Excel
reads a cell that starts with `-` as a formula.

Then run `y2y apply-edits` (§8) as usual.

Good to know:

- Only the description takes formatting. The summary, terms of use and
  acknowledgements are plain text.
- If you edit a layer on ArcGIS Online and then change the same dataset in
  the spreadsheet before pulling, `y2y` does not overwrite your ArcGIS Online
  edit. It says `not sent to ArcGIS Online` and tells you to run
  `y2y agol-sync pull <dataset_id>`, then `--accept` (keep the ArcGIS Online
  version) or `--reject` (keep the spreadsheet version).

---

## Quick help

- `y2y --help` and `y2y <command> --help` — every command and option.
- `CHEATSHEET.html` — the everyday command subset (open in a browser).
- `COMMAND_REFERENCE.html` — the full reference with lookup tables.
