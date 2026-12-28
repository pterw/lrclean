# LrClean guide

This is the manual. The [README](../README.md) is the short version: what the tool is, its promises and a quick
start. The promises are shown in [The rules in detail](#the-rules-in-detail). The checks under "Before a real run" are
not repeated here.

Contents: [Requirements](#requirements) · [Running](#running) · [Folders](#folders) ·
[Configuration](#configuration-workconfigjson) · [Commands](#commands) · [Exit codes](#exit-codes) ·
[The process, end to end](#the-process-end-to-end) · [Reject check verdicts](#reject-check-verdicts) ·
[Held and refused rows](#held-and-refused-rows) · [Copies that stay](#copies-that-stay) ·
[Report files](#report-files) ·
[The rules in detail](#the-rules-in-detail) · [Upgrading to 0.1.7](#upgrading-to-017) ·
[Common situations](#common-situations) · [Limits](#limits) · [Tests](#tests)

## Requirements

- Windows (tested on Windows 11). Paths, long-path handling and link tests are Windows-specific.
- Python 3.13 or later. Standard library only: the tool has no dependency.
- Lightroom Classic catalogs (`.lrcat`, SQLite). The catalog schema is undocumented; the tool was built against
  catalogs of 2024 to 2026 and reads only a few tables.
- For the backup and offload phases: two external archive drives, on two different volumes.

## Running

Run it as `lrclean [--base <tool folder>] <command> ...` (`python -m lrclean ...` does the same in a Python that has
`lrclean` installed). `--base` is the folder that holds `work/` and `out/`; it is the current folder by default, so
run the tool from its folder or pass `--base`. `lrclean --version` prints the version and needs no tool folder and no
configuration.

## Folders

| Folder | Tracked | Holds |
|---|---|---|
| `work/` | no | `config.json`, the work database `lrclean.sqlite`, catalog snapshots, journals, the staging folder |
| `out/` | no | Reports, manifests, verified lists, the reject check's outputs, stage and purge results |

`work/` and `out/` hold real file and folder names, so they are never committed. The tool's own folder is never
scanned, staged from or backed up. Make it outside the photo folders.

## Configuration: `work/config.json`

| Key | Meaning |
|---|---|
| `library_roots` | Folders on the system drive to inventory (the whole drive is fine). Add `C:\System Volume Information` to `exclude` and see `exclude` for other paths `inventory` names as unreadable. |
| `photo_root` | The folder you treat as the photo library; only files under it are backed up or offloaded |
| `catalog_roots` | Folders searched for `.lrcat` files (every connected drive is fine) |
| `backup_roots` | Folders on external drives that may already hold copies (read for the report) |
| `archive_roots` | The new top folder on each archive drive (at least two, on different volumes) |
| `live_catalog` | The path of your main catalog |
| `old_states` | Older states or backup copies of the live catalog: they neither reject nor keep, but their develop work and picks still keep a photo |
| `excluded_catalogs` | Catalogs whose records protect nothing (unreadable ones, or ones you judge irrelevant). `catalogs` still copies and reads them; only the verdicts ignore them. |
| `exclude` | Folders skipped during walks. An unreadable path makes its root's scan `partial`: add the unreadable subfolder (for a file, the folder that holds it) here and run `inventory` again. Excluding a root does not help; `inventory` says what to do instead. |
| `group_depth` | How many folder levels under `photo_root` make one group (a year folder) in the report |

A catalog's role is always given here, never guessed from its name or folder. An entry of `live_catalog` or
`old_states` that matches no catalog in the latest stored `catalogs` scans (including a previously configured root)
stops `report`, `rejects`, `copies` and `stage` with exit 4, naming it: correct it, or remove it if you deleted that
catalog on purpose.

Every command requires all keys except `archive_roots`. `archive_roots` is read only by `backup-plan`, `backup-run`,
`backup-verify`, `rejects`, `copies`, `stage` and `purge`; add it before `backup-plan`.
The report (`catalogs`, `inventory`, `hash`, `report`) runs without it. `undo` does not refuse a linked root at the
start. It still refuses a row with a link on the way from `photo_root` down, `photo_root` included (`parent_link`), and
a configuration that is spelled wrongly (exit 2): correct the spelling and run it again. While another mover apply runs
in the tool folder, `undo --apply` is refused (exit 6): let it finish, check the batch, then run it again.

Every command checks the configuration before it runs and names the key on refusal (exit 2). Every command except
`undo` refuses (exit 2) when any configured root it reads is itself a junction, symbolic link or mount point, naming
the key, the link and its target (for a `\\?\Volume{...}` target, give the drive a letter and configure that instead). Use absolute paths
without `.` or `..` segments or control characters. Write each backslash twice in JSON or use forward slashes.
Extended paths starting with `\\?\` require backslashes. Doubled separators are allowed only at the start of UNC and
extended paths. A single trailing separator and another letter case are fine.

A root (`library_roots`, `backup_roots`, `catalog_roots`, `archive_roots`, `photo_root`) and `--base` must not hold a
folder name ending in a dot or a space: Windows can drop that ending and open another folder. If the folder on the disk
has no such ending, take the ending out of the configuration. If it has, the tool cannot use that folder as a root or as
the tool folder. Purge or undo each staged batch with the version that staged it. Files and folders found below a root
keep their exact names, so a folder above it can be a root of a new tool folder. Add the old tool folder to `exclude`
there: otherwise its catalog copies count as catalogs and keep photos.

Within `library_roots`, `backup_roots` or `catalog_roots`, keep only the outer folder of an overlapping pair. Library
and backup roots must be separate. A catalog root inside a library root is fine for a whole-drive layout. The tool
folder can sit inside a root. Place `library_roots`, `backup_roots`, `catalog_roots` and `photo_root` outside the tool folder.

Use a drive-letter path for `photo_root` when running `stage` or `purge`.
`backup-plan` also accepts a share. It refuses (exit 2) a `photo_root` of the form `\\?\Volume{...}`: give the drive a
letter, and use the path with that letter. It also refuses an extended prefix spelled another way than `\\?\` or
`\\?\UNC\`, such as `//?/C:/Photos`: write that path as `C:\Photos`.
The tool folder must be on the same drive as the files `stage` moves: a file on another drive is held
`other_volume` and stays where it is.

## Commands

Every command that changes something is a dry run unless given `--apply`.

| Phase | Command | Reads | Writes |
|---|---|---|---|
| Report | `catalogs` | Every `.lrcat` under `catalog_roots` (as copies) | Snapshots in `work/catalogs/`, rows in the work database |
| Report | `inventory` | The raw, JPEG and sidecar (`xmp`, `acr`) files under `library_roots` and `backup_roots`, and the size of each Lightroom data folder (`.lrdata`). Dots and spaces at the end of a name do not count for its type | Rows in the work database |
| Report | `hash` | Files that need a sample or full hash (resumable) | Rows in the work database |
| Report | `report` | The work database | `out/01_catalogs.csv` to `out/11_not_read.csv` and `out/summary.md` |
| Report | `verify <folder>` | The raw files under the folder as you spell it, a dot or a space at its end included, and their copies on the backup roots, in full | Rows in the work database |
| Backup | `backup-plan` | The tree under `photo_root` and the work database | `out/backup-manifest-<n>.csv` per archive root and `out/backup-summary.md` |
| Backup | `backup-run <manifest> [--apply]` | The manifest you approved | Copies on the archive drive, a journal |
| Backup | `backup-verify <manifest>` | Every source and copy, in full | `out/backup-verified-<n>.csv` |
| Reject check | `rejects` | Fresh catalog snapshots, the verified backup lists | `out/rejects.csv`, `out/reject-removal-list.csv`, `out/rejects-summary.md` |
| Unrecorded copies | `copies` | Fresh catalog snapshots, the latest file scans and hashes, the verified backup lists, `out/purge-*.csv` | `out/copy-removal-list.csv`, `out/copies-summary.md` |
| Offload | `stage <list> --approved-sha256 <hex> [--only <source>]... [--apply]` | Either removal list (`out/reject-removal-list.csv` or `out/copy-removal-list.csv`) | Renames into `work/staging/<batch>/`, `work/journal/mover-<batch>.jsonl`, `out/stage-<batch>.csv` |
| Offload | `undo <batch> [--apply]` | The batch journal | Renames back, journal lines |
| Offload | `purge <batch> [--approved-sha256 <hex>] [--apply]` | The batch journal | Deletions from staging, journal lines, `out/purge-<batch>.csv` |

`backup-run`, `stage` and `purge` take `--stall-seconds <n>` (default 120): a read or write that makes no progress
for that long ends the run with exit 5.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Done (or nothing to do) |
| 2 | Configuration, list, journal or approval refused; nothing was changed |
| 3 | Lightroom is running, the list of processes cannot be read, or a lock file lies beside a catalog that is read |
| 4 | Evidence is stale or incomplete, or the work database is missing or older: the message says what to run again (`catalogs`, `inventory`, `hash`, `rejects`, `copies`) |
| 5 | A drive stalled; `stage` and `purge` print the batch and the journal that says where the run stopped (on stderr), `backup-run` the row it stopped on |
| 6 | Finished, but at least one row was held or refused (each named with its reason), a file-system or work database error stopped a command (the message names the file when the system reports one), or another mover holds the work folder, or its reservation cannot be held or closed |

## The process, end to end

This is the order the tool was used in. Lightroom is closed for every step unless a step says otherwise. A pass's
duration depends on the drives (their type, their connection, one archive drive or two) and on how much is read
again; see [Limits](#limits) for one example.

1. **Report.** `catalogs`, `inventory`, `hash`, `report`. Read `out/summary.md` first: it opens with what could and
   could not be read. Nothing outside the tool folder is changed by this phase. `hash`, `verify` and the report's
   verdicts skip file rows from partial scans. `verify` samples the backup copies it needs itself, so it can follow
   a new `inventory` without `hash`. `not_compared` counts the backup files that have the size of a raw it read in
   the folder, hold no sample hash and could not be sampled, for example because they are online-only, changed since
   `inventory`, locked by another program or on a drive that has gone since. While it is not 0, a file counted in
   `no_copy` can have its copy among them: connect the drive and make them readable, run `inventory` and then
   `verify` again. A backup drive that was not connected, or not read completely, at `inventory` is not counted.
   `verify` prints `mismatch` once for each backup copy that differs from its file, so a file with an exact and a
   corrupted copy counts in `verified` and in `mismatch`. `verify` refuses (exit 2) a text that names no exact
   folder, for example one with a wildcard.
2. **Backup.** `backup-plan`, then read each manifest and approve it by reading it: `backup-run` refuses a manifest that
   breaks its rules but takes no SHA-256 of it. `backup-run <manifest>` as a dry run, then with `--apply`; then
   `backup-verify <manifest>`. A rerun copies only what is missing. Planning needs at least one complete library scan
   and walks `photo_root` directly. `backup-plan` refuses if any archive drive is missing. It also refuses (exit 2) if
   two folders with photos have paths that look the same and differ only in how an accent is stored. It names both:
   rename one of them in Lightroom or, if Lightroom does not show it, in Explorer. The summary counts each file in a
   manifest if the file, or a folder above it, has a name that ends in a dot or a space. The summary's `## Not read`
   section names each file it could not read. Such a file is in no manifest: make it readable and run `backup-plan`
   again. `backup-run` refuses if its manifest's drive is missing. It copies and checks a file or a folder whose name
   ends in a dot or a space under that exact name. For each copy that failed, `backup-run --apply` names the file and
   the cause, for example a full drive, and ends with exit 6. Cure the cause and run it again: until each archive drive
   holds a verified copy, the photo stays off both removal lists. If an archive drive cannot hold a name that ends in a
   dot or a space, no rerun cures it. `backup-run` and `backup-verify` refuse the whole manifest (exit 2) when a row
   holds a relative path, a colon in a name, or a `.` or `..` part. If `out/backup-summary.md` is missing, the last
   `backup-plan` did not finish: run it again before you approve a manifest.
3. **Cull.** In Lightroom, flag the photos you want gone as rejected, in the live catalog or in any shoot catalog.
   Then close Lightroom. Do not use "Delete Rejected Photos" and do not move or rename files yourself.
4. **Reject check.** `catalogs`, then `rejects`. Read `out/rejects-summary.md`: the count per verdict, what each
   catalog rejected, and, as its last line, the SHA-256 of `out/reject-removal-list.csv`. `out/rejects.csv` gives
   every reject with its verdict and the evidence (`how_decided`). `rejects` selects rejects from the catalogs
   and uses hashes only from complete library scans when looking for twins. Run `inventory` before `rejects` and check
   that the library scan is complete: two kinds of sidecar that no catalog records, one named after the full photo name
   (`IMG_0001.ARW.xmp`) and one whose name ends in a dot or a space, are found only in the latest complete files scan.
   With a missing or partial scan, or a sidecar added since the scan, such a sidecar can be left out of the list.
5. **Pilot.** Pick a few rows (one with a sidecar, one with a twin if any). `stage <list> --approved-sha256 <hex>
   --only <source> ...` as a dry run, then with `--apply`. Open Lightroom: those photos show as missing. Close it,
   `undo <batch> --apply`, and check that nothing else changed. Opening Lightroom changes the catalogs, so run
   `catalogs` and `rejects` again before the next `stage`.
6. **Stage the list.** `stage` the whole list (dry run, then `--apply`). Files that fail a check are held, stay
   where they are, and are named with the reason.
7. **Remove from the catalogs.** In Lightroom, select the staged photos (they show as missing) and remove them from
   the catalog (Photo > Remove Photos, "Remove"). Close Lightroom.
8. **Purge.** `catalogs` again (your removal changed the catalog), then `purge <batch>` as a dry run: it lists every
   file it would delete, the space it frees and the purge set's SHA-256. Approve that SHA-256 and run
   `purge <batch> --approved-sha256 <hex> --apply`. After this, the two archive copies are the only copies.
9. **Unrecorded copies.** `catalogs`, `inventory` and `hash` (a fresh `inventory` makes `hash` read every file
   again, which takes hours on a large library), then `copies`. Read `out/copies-summary.md`: the files examined
   and held per reason, the copies per folder, any photos under `photo_root` not covered by `hash`, and, as its
   last line, the SHA-256 of `out/copy-removal-list.csv`.
   Then steps 5 to 8 with that list. Do not edit `work/config.json` between `copies` and the last `stage` of its
   list; after an edit, run `copies` again.

If a run is interrupted, run the same command again: the journal records every step before it happens, and
`undo` and `purge` place an unfinished step by looking at the disk. `purge` never deletes a file whose `stage` or
`restore` step did not finish and that is still in staging: it holds the row (exit 6) and directs you to run
`undo` to check or restore it, or inspect the journal.

## Reject check verdicts

| Verdict | Meaning |
|---|---|
| `on_list` | Passes every check: on the removal list |
| `kept_in_live` | Rejected in a shoot catalog, but the live catalog records it without rejecting it |
| `kept` | Another catalog records it without rejecting it |
| `kept_for_work` | Some catalog holds develop work or a pick for it |
| `kept_at_old_path` | Some catalog holds develop work or a pick for it, or for its sidecar, under an old path, where no other file is now. `developed_in` in `rejects.csv` names the catalog and the path: see [Common situations](#common-situations) |
| `missing` | Rejected, but the file is no longer on disk |
| `placeholder` | An online-only file: never opened, never moved |
| `sidecar_name` | The photo has a sidecar file whose name ends in a dot or a space. `rejects.csv` names it. Rename it first: see [Common situations](#common-situations) |
| `outside_backup` | Not inside the backed-up folders |
| `changed_since_backup` | Changed after its backup copy was verified |
| `no_archive_copy` | No verified copy on one of the archive drives |
| `coverage_incomplete` | Some catalog could not be read, so nobody can say no catalog keeps it |

## Held and refused rows

`stage` and `purge` hold a row that fails a check. `undo` refuses it. The other rows continue, and the command ends with
exit 6. The output gives one of these reasons for each row. "Make the list again" means: run `catalogs`, then `rejects`.
If you added a sidecar after the last `inventory`, run `inventory` before `rejects`. If you restored a photo from an
archive drive, run `inventory` and `hash` before `rejects`.
For a list of copies, run `catalogs`, `inventory`, `hash` and `copies`. Then approve the new list.

An archive copy can differ from the photo on your drive. Then `backup-run` says `conflict`, or
`out/backup-verified-<n>.csv` says `different`. To replace the archive copy:

1. Open the photo on your drive. If it is damaged, stop and leave the archive copy: it can be the only good one.
2. Move the archive copy to a folder outside the archive, and keep it.
3. Run `backup-run` with `--apply`, then `backup-verify`.

| Reason | Given by | What it means | What to do |
|---|---|---|---|
| `missing` | `stage` | The file or a sidecar is not in its folder, or it or the folder could not be read. | If an earlier batch staged the file, do nothing. If you moved the file, put it back. If the file or the folder cannot be read, make it readable and run the command again. In every other case, make the list again. |
| `changed` | `stage` | The file or a sidecar changed after the list or the backup was made. | Do step 2 of the process again. If the archive copy differs, replace it as described above this table. Then make the list again. |
| `placeholder` | `stage` | The file is online-only. Its content is not on this disk. | Do nothing: the tool never opens or moves it. To include it, download it with the sync client, then do step 2 of the process and make the list again. |
| `name_ambiguous` | `stage` | Two names in the folder are the same except for upper and lower case, or for the way an accent is stored. | Rename one of the files in Lightroom or, if Lightroom does not show the file, in Explorer. Then do step 2 of the process again and make the list again. |
| `shared_sidecar` | `stage` | Two rows of the list name the same sidecar. | Do nothing: both photos stay. The tool does not choose between them. |
| `no_archive_copy` | `stage` | An archive drive has no verified copy of the file, or the copy changed after it was verified. | Connect both archive drives. Do step 2 of the process again. If the archive copy differs, replace it as described above this table. Then make the list again. |
| `archive_mismatch` | `stage`, `purge` | The named archive copy is missing or different, or it is on the same drive as the file or as the other copy. | Connect both archive drives, and make sure that each archive root is on a drive of its own. If the row is staged, run `undo` first. Do step 2 of the process again. If the archive copy differs, replace it as described above this table. Then make the list again. |
| `twin_mismatch` | `stage`, `purge` | The identical photo that stays is missing or different. | Leave this photo where it is. Check the identical photo that the output names, and restore it from an archive drive if it is gone or damaged. If this one is staged, run `undo`. Then make the list again. |
| `read_error` | `stage`, `purge` | The named file could not be read. | Close other programs that use the file. Check that its drive is connected. Then run the command again. If the reason stays, the file or its drive may be damaged; the row is not moved or deleted. |
| `other_volume` | `stage` | The tool folder is not on the same drive as the file. | Undo or purge every staged batch. Move the tool folder to the drive of the photos, then make the list again. |
| `parent_link` | `stage`, `undo` | A folder on the path of the file is a junction or a symbolic link. | Put a real folder in place of the link, then run the command again. |
| `staging_exists` | `stage` | A file is already at the place in the staging folder where this file would go, or that place could not be read. | Run `stage` again. Each run uses a new batch folder. |
| `rename_failed` | `stage` | A file could not be moved. The files of the row were put back. | Close other programs that use the file, then run `stage` again. |
| `rollback_failed` | `stage` | A file could not be moved, and the row could not be put back. The run stopped. | Run `undo <batch>` as a dry run, then with `--apply`. If `undo` refuses the row, read the journal that the output names. `out/stage-<batch>.csv` shows this row as `rename_failed` or `changed`. |
| `family_incomplete` | `purge` | Not every file of the row is staged, or a step did not finish. | Run `undo <batch> --apply`, then make the list again. |
| `staged_changed` | `undo`, `purge` | The staged file changed, or it could not be read. For `purge`, it can also be gone. | Close other programs that use the file and run the command again. If the reason stays, copy the photo from an archive drive by hand if you want it back. If files of the photo are still in the staging folder of the batch, do not delete them. |
| `staged_missing` | `undo` | The staged file is gone. | Copy the photo from an archive drive by hand if you want it back. If files of the photo are still in the staging folder of the batch, do not delete them. |
| `unplaced` | `undo`, `purge` | A step did not finish, and the disk does not show where the file is. | Connect the drive and run the command again. If the reason stays, read the original path and the staged path in the journal. If both files exist, move one of them to another folder by hand. If neither exists, copy the photo from an archive drive. |
| `outside_folders` | `undo`, `purge` | The journal names a path outside `photo_root` or outside the staging folder. | Set `photo_root` to the folder it named when you staged the batch, and put the tool folder back in its place. Then run the command again. |
| `purged` | `undo` | A file of the row was deleted by `purge`. | Copy the photo from an archive drive by hand if you want it back. If files of the photo are still in the staging folder of the batch, do not delete them. |
| `parent_missing` | `undo` | The folder of the original file is gone or cannot be read. | If the folder is gone, make it again at the same path. If it cannot be read, make it readable. Then run `undo` again. |
| `original_exists` | `undo` | A file is already at the original path, or the path could not be read. | If a file is there, move it to another folder. If the path cannot be read, make it readable. Then run `undo` again. |
| `never_moved` | `undo` | The file is at its original path. `stage` never moved it. | Do nothing. This row is not an error. |

## Copies that stay

`out/copies-summary.md` counts the files that `copies` examined and did not put on the list, under the first of these
reasons that applies.

| Reason | What it means | What to do |
|---|---|---|
| `outside_photo_root` | The file is outside `photo_root`. | Do nothing: the tool moves only files inside `photo_root`. |
| `placeholder` | The file is online-only. | Do nothing: the tool never opens or moves it. |
| `recorded` | The main catalog or a shoot catalog records the file. | Do nothing. The identical photos that a catalog records are counted here too. |
| `work` | A catalog holds develop work or a pick for the file, or its develop state cannot be read. | Do nothing: the photo stays. |
| `sidecar` | A sidecar of the file is on the disk or in a catalog. | Do nothing: a copy with a sidecar stays. |
| `twin_rejected` | The main catalog rejects an identical photo and keeps none. | Finish the reject first with steps 4 to 8 of the process. Then do step 9 again. |
| `changed` | The file changed or went away after the last `inventory`, or it could not be read. | Run `inventory` and `hash`, then `copies`. |
| `no_archive_copy` | An archive drive has no verified copy of the file, or the file or the copy changed after the backup. | Connect both archive drives. Do step 2 of the process again. If the archive copy differs, replace it as described in [Held and refused rows](#held-and-refused-rows). Then run `copies`. |
| `no_keeper` | No identical photo is kept in the main catalog, and the file is not a copy of a reject that the reject check lets leave. | To keep one of the identical files, import it into the main catalog. Then do step 9 of the process again. |

## Report files

`report` writes these files to `out/`. Read `summary.md` first. In the CSV files, the column `how_decided` says how each
row was decided. No file of the report is a removal list.

| File | What it lists |
|---|---|
| `summary.md` | What the tool could and could not read, then the totals of each CSV file |
| `01_catalogs.csv` | Each catalog: its role, its status, its number of records, and why it could not be read |
| `02_shoot_catalogs.csv` | Each shoot catalog: how many records of its photos and sidecars are present or not read (usually two records for one file), how many of those files are missing, its root folders, and the number of photos in those folders that no catalog records |
| `03_safe_candidates.csv` | Photos that no catalog records and that are identical to a recorded photo. The file is empty while `summary.md` names a cause under "Limiting causes". |
| `04_needs_your_eye.csv` | Files that you must look at: identical copies, two names of one file, files that changed after the scan, files that could not be compared, and files that wait until every catalog can be read |
| `05_external_copies.csv` | Each folder group: how many raw files have a copy on the backup roots. It also counts the raw files that are only on a backup root. |
| `06_raw_jpeg_pairs.csv` | Each folder: the JPEG files beside a raw file of the same name, their size, and how many of them a catalog records |
| `07_large_unreferenced.csv` | Folders with photos that no catalog records and that match no other library file, largest first |
| `08_missing.csv` | Photos and sidecars that the main catalog records and that the scans did not find: missing, on a drive that is not connected, or in a place that was not read |
| `09_containers.csv` | Lightroom data folders (`.lrdata`): the type, the size, and whether Lightroom can build the folder again |
| `10_loose_photos.csv` | Folders outside `photo_root` that hold photos |
| `11_not_read.csv` | What the tool did not read: online-only files, unreadable folders, links, roots and catalogs |

## The rules in detail

These rules are enforced by the code, and each has a test that names it. The README lists the promises; this is
the full text.

- **Catalogs are never written.** A catalog is copied, with its `-wal` and `-shm` files, into `work/catalogs/` and
  read there. Removing a photo from a catalog is always done by you, in Lightroom.
- **Nothing moves without your approval of the exact list.** A removal list and a purge set are approved by their
  SHA-256, and the command refuses any other file. A backup manifest is approved by reading it: `backup-run`
  refuses a manifest that breaks its rules but takes no SHA-256 of it.
- **Backups come first.** A file leaves the drive only when a verified copy of it exists on each of two archive
  drives (verified by full SHA-256, not by size or name). The tool refuses two archive roots on one volume, and at
  `stage` and `purge` it refuses a file whose archive copy is on the same volume (by volume serial) as the file or as
  the other copy. That the two archive drives are separate physical drives is yours to check.
- **A reject leaves only when every check passes:**
  - every catalog that records it has rejected it (the copies of the live catalog excepted);
  - no catalog holds develop work or a pick for it, with one narrow exception: a byte-identical copy whose
    develop settings equal those of a twin that stays;
  - it exists, is not an online-only placeholder, and lies inside the backup;
  - its sidecars pass the same tests, because a raw and its sidecars leave together or not at all (a sidecar is
    `IMG_0001.xmp`, `IMG_0001.ARW.xmp` or the same names with `.acr`; `rejects` finds the whole-name ones, and those
    whose name ends in a dot or a space, in the files scan; `IMG_0001.ARW.xmp` also belongs to a photo named
    `IMG_0001.ARW.ARW`, and stays when either photo is kept);
  - every catalog that could record it was read.
- **A copy leaves only when its twin stays.** A file on the copy list is recorded by no live or shoot catalog, has
  no sidecar, no pick and no develop work in any catalog read, and is byte-identical to a file the live catalog
  records (not rejected) at its own path, or to a reject that the reject check's rules let leave. `stage` and
  `purge` hash the copy, both of its archive copies and, where the row names one, its twin again.
- **Two steps, the first reversible.** `stage` renames files into `work/staging/<batch>/` on the same drive and
  writes a journal line before every step. `undo` renames them back. `purge` hashes every file and both of its
  archive copies again, checks them once more right before it deletes, and deletes only the set you approved.
- **It stops rather than guesses.** A running Lightroom, a catalog lock, a changed catalog, an incomplete scan, a
  stalled drive or a damaged journal stops the command with a distinct exit code, before it changes anything.
- **Placeholders are never opened.** Online-only files of a cloud sync client are listed and left alone. Keep the
  sync client off while the tool works.

## Upgrading to 0.1.7

This version adds two columns to the work database. Close Lightroom, then do these steps in order:

1. Run `catalogs`. Until you do, each command that reads the work database stops with exit 4. `undo`, `backup-run` and
   `backup-verify` do not read it and work at once.
2. Run `inventory`. Until you do, `verify`, `report`, `rejects` and `copies` stop with exit 4.
   If `inventory` did not finish, run it again. If it reports a root as partial, do what it prints and run `inventory`
   again: `rejects` can miss a sidecar when a library root's scan is partial. Make an unreadable file or folder readable
   if you can: in a folder you `exclude`, `rejects` does not find the two kinds of sidecar named in step 4 of
   [The process, end to end](#the-process-end-to-end).
3. Run `hash`. After a new `inventory` it reads the files again, which takes hours on a large library.
4. If you approved a removal list and did not stage it, run `rejects` or `copies` again and approve the new list. Each
   run of `catalogs` makes an earlier list too old to stage.

To purge a batch that is already staged, you need only step 1. To undo it, you need no step.

Two cases need the old version. If a root in the configuration or `--base` ends in a dot or a space, purge or undo each
staged batch with the version that staged it, before you upgrade: see [Configuration](#configuration-workconfigjson). If
0.1.5 staged a batch with a `--base` of the form `\\?\Volume{...}`, this version cannot undo or purge it: do that with
0.1.5 or 0.1.6 and that same `--base`.

You can go back to 0.1.6: it opens the updated database. When you return to 0.1.7, do these steps again.

## Common situations

- **Exit 3, "a .lock lies beside ..."**: a catalog was not closed cleanly. The message names every such catalog.
  Open each in Lightroom and quit; the lock goes away. The tool never removes a lock. A catalog that cannot be
  opened can be added to `excluded_catalogs`, after checking that it records nothing you care about. Opening
  catalogs changes them, so run `catalogs` and `rejects` again afterwards.
- **A catalog that cannot be read**: `catalogs` prints `unreadable: <catalog>: <reason>` for each one it could not
  read in that run; the reason is also in the Coverage section of `out/summary.md` and in `out/01_catalogs.csv`. It
  limits coverage until it can be read or you add it to `excluded_catalogs`.
- **Exit 4 from `purge` right after you removed the staged photos in Lightroom**: expected. Run `catalogs` (not
  `rejects`), then `purge` again.
- **Exit 4, "run catalogs again"**: a catalog changed since its snapshot (you opened Lightroom). Run `catalogs`,
  and `rejects` if the message asks.
- **Exit 4, "catalog coverage is incomplete"**: the message names each cause and its cure. Connect the drive,
  restore a catalog root folder (or update `catalog_roots`), make an unlistable folder readable, restore or re-add a
  removed root's changed catalog, add a catalog that cannot be read to `excluded_catalogs`, or run `catalogs` again,
  as it says (`stage` delegates removed, disconnected and non-folder root changes here too; `purge` checks coverage
  only).
- **Exit 4, unset or unusable `live_catalog`**: `rejects` and `copies` stop when `live_catalog` is not set in
  `work/config.json`, was read as `empty`, `partial` or `unreadable`, holds no image rows, has no flags set, or sits
  under a disconnected, non-folder or removed root. Follow the message: set `live_catalog` to the working catalog,
  open it whole in Lightroom, set flags in Lightroom, connect the drive or restore its root folder, then run `catalogs`
  again.
- **A row held at `stage` or `purge`**: the file, a sidecar, an archive copy or the twin changed, is gone or could
  not be read (`read_error`: another program holds it, a bad sector, a drive removed during the read). The row stays
  where it is and the other rows go on; read the named file and reason. The line under a held row names that file;
  for a `purge` row held on a file in staging (`family_incomplete`, for example) it is the staged path, while the row
  keeps its original path as its name. The table [Held and refused rows](#held-and-refused-rows) says what to do for
  each reason.
- **Exit 6, another mover is running in this tool folder**: a `stage --apply`, `undo --apply` or `purge --apply`
  already holds the work folder. Wait for it to finish, check its batch and journal, then run the command again.
- **A photo kept at an old path**: its folder was renamed or moved, the drive with that path is not connected, or the
  catalog names the photo through a junction, a mapped letter or a share. Connect the drive, or open the catalog that
  `developed_in` names and point the folder to its new place there. Then do step 2 of the process again and run
  `catalogs` and `rejects`. If you want the photo gone all the same, reject it in that catalog too; develop work there
  still keeps it.
- **A sidecar name that ends in a dot or a space**: Windows Explorer does not support such a name. In PowerShell, write
  the full path behind `\\?\` and give the file the whole name of its photo, here for `IMG_0001.ARW`: `Rename-Item
  -LiteralPath '\\?\D:\Photos\IMG_0001.xmp ' -NewName 'IMG_0001.ARW.xmp'`. `rejects` finds that name in the files scan,
  so the file leaves with its photo. A file named `IMG_0001.xmp` leaves with its photo only when a catalog records it
  for that photo. If a file with the new name exists already, PowerShell refuses the rename: look at both files and give
  the one you do not keep a name of its own, such as `IMG_0001-old.xmp`. It then stays on the disk and no longer holds
  the photo. Then run `inventory`, do step 2 of the process again and run `rejects`.
- **A photo you expected on the list is kept**: `out/rejects.csv` says which catalog keeps it and why. Develop
  settings changed in Lightroom (even by opening a photo in Develop) can end a twin's match.

## Limits

- **Slow on purpose.** Each file is read three times at `stage` (system drive and both archive drives) and again at
  `purge`, one file at a time. How long a pass takes depends on the drives (their type, their connection, one
  archive drive or two) and on how much is read again. One real run, as an example and not as the tool's speed:
  about 143 GB staged in 75 minutes and purged in 76 on two USB hard drives.
- **`purge` cannot be undone.** Only the two archive copies remain. Restoring from them is done by hand.
- **Sync clients.** A file moved out of a synced folder is deleted from the cloud copy when the sync client next
  runs. Keep it off from `stage` until `purge` has finished, and decide before you turn it back
  on.
- **A sidecar whose name holds `;`** keeps its photo from leaving through a removal list: the list joins sidecars
  with `;`, so the row is held.
- **A catalog whose file name is 248 UTF-16 units or longer** may not be readable on Windows: SQLite could not open
  its snapshot copy in one test (SQLite 3.49). The snapshot folder fits, but the catalog is reported as `unreadable`
  with SQLite's reason and limits coverage, so `stage` and `purge` can refuse with exit 4.
- **A destination name of 243 UTF-16 code units or more.** `backup-plan` can list it, but `backup-run` refuses
  the manifest and names the file (exit 2). The part suffix adds 13 units to the destination name, and Windows
  allows 255 units per component. A character outside the Basic Multilingual Plane, such as an emoji, takes two
  units. Rename the file in the library and plan again.
- **A read-only photo** stops `purge` with exit 6 after its sidecars are deleted (their archive copies were checked
  just before). Clear the read-only flag, run `purge` as a dry run again and approve the new SHA-256: the old one is
  refused (exit 2) because the sidecars are gone. A read-only sidecar stops `purge` at that sidecar, as sidecars go
  first.
- **Time of check.** A change made in the moment between the last check and a rename or a delete is not seen.
- **A crash-left `-wal` beside the work database.** A reading command leaves the work database and its `-wal` byte-identical; SQLite rewrites the `-shm` index, or creates it when it is missing.
- **Links above a root, cloud-sync folders, and `subst` letters.** A link in a parent folder above a configured root,
  a cloud-sync folder that is not a reparse point, and `subst` drive letters are not refused. The report and
  `verify` know one file under two spellings as one file. For `subst`, `stage` and `purge` hold the row as
  `archive_mismatch` because they compare volume device IDs; full volume identity of the configured roots is
  deferred.
- **Shares and device numbers.** A share can report 0, or the number of another share, as its device. Two files with
  equal file indexes on such shares then count as one file: the report holds them for a look, and neither counts as a
  copy of the other. A sector copy (a clone) of the library's drive can carry the device number and the file indexes
  of the original. Its files then count as the library files themselves, not as backups (#115).
- **Renamed photo folders.** A catalog keeps a photo, or holds it for its develop work or a pick, by the path that it
  records, and Lightroom corrects that path only in the catalog that is open. A shoot catalog or an old state that
  still names the old folder can stop doing so, and a photo that only it protected can then come on a removal list.
  `rejects` recognizes such a photo by its file name and capture time and holds it when that catalog has develop work
  or a pick on it (`kept_at_old_path`). It does not hold a photo that the catalog only records, one that was renamed
  itself, or one without a capture time, and `copies` does not look for old paths (#117).
  After you rename or move a photo folder, first correct it in every catalog that records its photos, old states
  included. Then run `catalogs`, `inventory` and `hash`, then `backup-plan`, `backup-run --apply` and `backup-verify`,
  and only then `rejects` or `copies`. Without the new copies the renamed photos stay off both lists.
- **Upgrading after configuring a root's real path.** Before replacing a linked root in `work/config.json` with its
  real path, purge or undo every staged batch, then run `backup-plan` and `backup-verify` again. Earlier manifests
  and journals keep the spelling they were made with, and a purge of an older batch holds `archive_mismatch`
  (exit 6) and moves nothing.
- **NTFS required only for `stage` source and staging volumes (#19).** `stage` (dry-run and `--apply`) refuses
  with exit 2 before opening the work database, reading photo contents, or creating staging or journal files
  when the resolved volume of `photo_root` or the tool/staging folder is non-NTFS (such as exFAT or FAT32) or
  cannot be identified. This NTFS requirement applies only to source and staging volumes; existing archive
  availability, distinct-volume, and content-verification requirements still apply.
- **One mover writer per work folder.** On this computer, at most one `stage --apply`, `undo --apply` or
  `purge --apply` can run in one tool folder at a time, across batches and command names. A second one is refused
  with exit 6 and changes nothing; let the active run finish and check the batch before trying again. A mover run
  by another Windows account can be refused with `cannot reserve its work folder` and Windows error 5 instead of
  the busy text; the advice is the same. Dry runs do not reserve the folder and may see a changing state. This
  protection does not coordinate older versions of `lrclean`, other computers, the same tool folder reached under two
  volume numbers (for example directly and through a share that reports another number), a replaced work folder
  during a run, separate tool folders on the same library, or external programs.
- **Windows only.** See [Requirements](#requirements).
- **Lightroom's catalog format is private.** A future version could change the tables the tool reads. What the
  tool cannot read it reports as unreadable or unknown, and an unknown develop state keeps the photo.

The full list, and every rule the code holds, is in the design: [`docs/process/specs/2026-11-11-lr-cleanup-design.md`](process/specs/2026-11-11-lr-cleanup-design.md)
(sections "Known limits" and "Rules the code must hold").

## Tests

```
python -m unittest discover -s tests
```

The tests run on synthetic photo trees and synthetic `.lrcat` files built in temporary folders; none touches a real
folder, and the run prints how many there are. The files in `tests/mutants/` list planted defects in the decision
code; they are run by a separate mutation runner that is not part of this repository, and CI does not run it.
