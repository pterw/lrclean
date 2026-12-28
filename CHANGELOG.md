# Changelog

## 0.1.7 - 2026-12-28

- Added: `lrclean --version` prints the version.
- Added: the backup summary gives the number of files under a name that ends in a dot or a space.
- Changed: the work database gains columns. After the upgrade, run `catalogs`, `inventory` and `hash` before
  `verify`, `report`, `rejects` or `copies`; until `catalogs` has run, a command that opens the database stops with
  exit 4.
- Changed: `verify`, `report`, `rejects` and `copies` refuse a files scan made by 0.1.6 or earlier with exit 4, because
  it holds no device numbers and lists no sidecar whose name ends in a dot or a space; run `inventory` and `hash`
  again (#31).
- Changed: `verify` ends its line with a new count, `not_compared`: the backup files of a matching size that it
  could not sample. The file of such a copy was counted in `no_copy` without a word.
- Changed: `backup-plan` refuses a `photo_root` below which no manifest can name a file (exit 2): a
  `\\?\Volume{...}` path (give the drive a letter), or an extended prefix spelled another way than `\\?\` and
  `\\?\UNC\`, such as `//?/C:/...`. `backup-run` and `backup-verify` refuse a manifest (exit 2) that holds such a
  path, a relative path, a colon in a name, or a `.` or `..` part.
- Fixed: the report lists a missing photo also when another folder of the same name holds a photo with the same
  file name and capture time (#26).
- Fixed: `verify` after a new `inventory` no longer counts a real backup copy as `no_copy`: it samples the copies
  `hash` has not read yet (#113).
- Fixed: a file reached through two spellings of one folder (a `subst` or mapped letter, a share) no longer becomes
  a safe candidate of itself or its own verified backup copy in `report` and `verify` (#31).
- Fixed: the backup summary names each file it could not read, under the count of unlisted folders or files.
- Fixed: `backup-plan` left out a photo folder without a word when the path of another one differed from its path only
  in how an accent is stored. It now refuses (exit 2) and names both folders.
- Fixed: `backup-run --apply` says why a copy failed. Before, the output gave only `failed`.
- Fixed: `backup-plan` and `backup-verify` replace their files only when the new ones are written whole. A
  stopped run no longer leaves a cut manifest that `backup-run` accepts.
- Fixed: a file or folder whose name ends in a dot or a space, or is a device name such as `NUL`, is opened under its
  own name, not as its neighbour or the device; a path is measured in UTF-16 units (#32).
- Fixed: photos and sidecars whose name ends in a dot or a space are now inventoried by their type, and a folder
  that holds only such photos is selected for the backup. A sidecar holds its photo, and the report pairs a raw
  with its JPEG, past the same ends (#32).
- Fixed: photos and folders whose names end in a dot or a space are backed up, staged, restored and purged under those
  exact names. Before, the backup left them out or stopped (#32).
- Fixed: `rejects` holds a photo that another catalog picked or edited under an old path, after its folder was renamed
  or moved (`kept_at_old_path`). Before, it could come on the removal list without a warning (#117).
- Fixed: `rejects` holds a photo whose sidecar file has a name that ends in a dot or a space. Before, the photo left
  without its sidecar.
- Fixed: a configured root or `--base` with a folder name ending in a dot or a space is refused (exit 2) instead of
  naming another folder.
- Fixed: `verify` answers for the folder as it is spelled and no longer for a neighbour without the dot or the space at
  the end. A text that names no exact folder, such as one with a wildcard, is refused with exit 2, no longer exit 4.
- Fixed: when the batch folder itself is a link, `purge` no longer removes empty folders in the place that the link
  leads to.
- Fixed: a second mover apply (`stage --apply`, `undo --apply` or `purge --apply`) in the same work folder on this
  computer is refused with exit 6 until the first finishes; dry runs are not guarded, and older versions, other
  computers and separate work folders are not coordinated.
- Fixed: `report`, `undo` and the mover gate now reach the tool's own files in a tool folder with a long path (#21).
  CI now runs the suite with Windows long paths off, as most users have them.
- Fixed: an error message no longer shows the `\\?\` prefix that the tool puts before a long path.
- Fixed: the logo and the links of the README work on its PyPI page. They were relative, which PyPI does not resolve.

## 0.1.6 - 2026-12-10

- Fixed: if the work database vanishes during an existing-database open, the command reports it missing
  and leaves it absent (#94).
- Fixed: stage and purge refuse a photo root without a drive letter before opening the work database,
  reading photo content or writing (#31).
- Fixed: stage requires the matching removal-list digest in the final summary section (#99).
- Internal: the open mode, the removal-list proof and stored-hash validity are each decided in one place (#93,
  #95, #96).
- Fixed: when `stage --apply` halts on a failed rollback, earlier clean-rollback rows keep `rename_failed`
  while the halted row is reported separately as `rollback_failed` with observed staged path(s) (presence
  only) or uncertain placement and the journal path before any optional CSV write; `purge` no longer promises
  that `undo` will place an open step (#19).
- Known limit (#19 remains open): cross-directory renames on exFAT and FAT32 change the Windows file index.
  `stage` (dry-run and `--apply`) now refuses non-NTFS or unidentified resolved `photo_root` or staging
  volumes with exit 2 before opening the work database, reading photo contents, or writing staging/journal
  files; the NTFS requirement applies only to source and staging volumes, while existing archive availability,
  distinct-volume and content verification requirements still apply.

## 0.1.5 - 2026-12-09

Safer first runs and real roots. Only `catalogs` creates or updates the work database, a command that only reads it
no longer changes it, and a configured root that is itself a link is refused.

- Fixed: a configured root that is itself a junction, symbolic link or mount point is refused with exit 2, naming the key, the link and its target; `undo` checks none, so a batch can always go back (#56).
- Fixed: a command that reads the work database no longer creates, migrates or checkpoints it; a missing or older database is refused with exit 4 before anything is written, and `catalogs` refuses a linked tool folder or a running Lightroom before it creates the database (#57).
- Internal: the rule 43 stall test runs on the test's own clock, so CPU load no longer makes it fail (#39).
- Internal: `cli.main` maps the errors it handles through one table, and `stage` and the freshness check decide in
  smaller functions, with no behaviour change.

## 0.1.4 - 2026-12-07

Internal boundaries. No command, output, exit code or file move changes: the commands, their tests and the report
build are split into modules with one job each.

- Internal: split `lrclean/cli.py` into entry point, shared helpers, and analysis, backup, and mover command modules with no behaviour change (#58).
- Internal: split the large CLI, backup, and end-to-end test suites along behaviour boundaries (#58).
- Internal: extract `report` generation into `lrclean/report_build.py` and shared scan-state queries into `lrclean/scan_state.py`, separating structured report construction from CLI file writing and printing with no output change (#58).
- Internal: `lrclean/file_views.py` decides file pairs and reclaimable space in smaller functions, with no output
  change.
- Internal: every module and every deciding function has a docstring, and every test states its GIVEN, WHEN and
  THEN.

## 0.1.3 - 2026-12-01

Catalog roles, coverage limits and skipped links. `report`, `rejects`, `copies`, `stage` and `purge` share one
coverage and stale-cause decision, unmatched catalog entries are refused, and skipped child links are recorded.

- `backup-run` refuses a manifest whose destination, with links resolved, is its archive root itself, before anything
  is written (rule 16, #42).
- `purge` prints the staged path under a held row whose file is in staging; the row keeps its original path as its
  name (#41).
- `summary.md` of the report lists the scan of a catalog root removed from `catalog_roots`, as the reject and copies
  summaries do; its catalogs still decide (#23).
- `report`, `rejects`, `copies` and `stage` refuse a `live_catalog` or `old_states` entry that matches no stored
  catalog, naming it (exit 4), instead of treating that copy as a shoot catalog (#22).
- `report`: a catalog root that is not connected now limits coverage, as it does for `rejects`, `copies`, `stage`
  and `purge`. No file is then a safe candidate, and section 11 names the root (#27).
- `stage`, `purge`, `copies` and `rejects`: incomplete-coverage refusals (in `stage`, `purge` and `copies`) and
  unset, unusable or disconnected-root `live_catalog` refusals (in `rejects` and `copies`) name a cure that can
  work for each cause, not only "run catalogs again" (R5).
- `inventory`: an unexcluded child link or junction it does not enter in an inventoried folder (excluding
  sizing-only preview caches) is recorded, and `11_not_read.csv` lists it as `link_not_followed`; it reaches no
  verdict (#20).

## 0.1.2 - 2026-11-28

The mover and the backup. A row that `stage` or `purge` cannot check is held instead of dropped or stopping the run,
and `backup-run` refuses more manifests before anything is written.

- `stage` and `purge` refuse a linked tool folder, and `backup-plan` a missing archive drive, before the work
  database is opened, so nothing is created where a link leads; `undo` checks the link in `main` too (#25); a linked
  `work/catalogs` that cannot be listed is named as a link (R1).
- `backup-run`: a destination that became an online-only placeholder after it was verified is `dest_placeholder` in
  the dry run (exit 0, as for every dry run) and with `--apply` (exit 6), no longer `already_verified` or `verified`
  (#24).
- Section 5 of the report no longer counts a backup copy that became an online-only placeholder as copied, and
  `verify` no longer selects it from an old sample; its stored hash is removed when `hash` finds it (#24).
- `verify` counts each corrupted copy as a mismatch, also when another copy of the file is exact, and section 5 of
  `summary.md` totals the library's raws and the backup-only raws apart (#28).
- `purge` holds a row whose only files are still in staging under a `stage` or `restore` step that never finished
  (`family_incomplete`, exit 6) instead of dropping it with exit 0 (#33).
- `backup-run` refuses a manifest whose destination file name is 243 or more UTF-16 units, naming the file,
  instead of failing that row at every copy (#18).
- `backup-run` refuses a manifest whose destination lies below, or is itself, a junction or link inside an archive
  root that leads into a library root or out of the archive root, instead of writing the copy there or setting the
  time of the file the link leads to (rule 17).
- `stage` and `purge` hold a row whose file cannot be read (`read_error`, naming the file) and go on with the next
  row, instead of stopping the whole run (#29).
- `stage` and `purge` print the batch and the journal on stderr when a stalled drive ends the run (exit 5), as
  `backup-run` prints its row (#30).
- Catalog file names near the 255 limit (counted in UTF-16 units, #18): the snapshot folder name always fits,
  `stage` and `purge` no longer refuse (exit 3) for a `.lock` that cannot exist, and the reason shown for such a
  catalog is now SQLite's own. A catalog whose file name has 248 to 255 units is still not read on Windows with
  SQLite 3.49 (it cannot open the copy), and, being `unreadable`, it limits coverage. `catalogs` checks that
  Lightroom is not running before it reads a `-wal` file.
- `backup-run`: a destination that already holds the same content but another modification time gets the
  source's time; if that cannot be set, or the destination has other hard links, the row stays `already_there` and
  one line names the file (#12).
- A sidecar named after the whole photo name (`IMG_0001.ARW.xmp`) is matched to its photo: `rejects` lists it with its
  photo and `copies` holds a copy that has one (#11). It still belongs to a photo whose own name ends that way
  (`IMG_0001.ARW.ARW`) too, and it stays when either photo is kept.
- `catalogs` ends with exit 3 only for Lightroom running or an unreadable process list; any other `RuntimeError` in a
  catalog scan is no longer reported as "Lightroom running" (R4).
- Internal: `backup-run` reads the archive number once, and the exit-code test table has one column for each meaning
  (R3). No behaviour changes.

## 0.1.1 - 2026-11-27

Messages, refusals and exit codes. No verdict about which file may leave the drive changes.

- Output: the tool writes UTF-8, so a path outside the Windows code page is printed instead of stopping the command,
  also when the output is redirected to a file (#16).
- Exit codes: every situation the guide lists ends with its code and one line, never a traceback: an archive drive
  that is not connected (2), a process list that cannot be read (3), a file of the tool folder or a work database that
  cannot be written, opened or is locked (6).
- `backup-plan` refuses when any archive drive is missing; `backup-run` only when the drive of its own manifest is,
  so the archive drives can be backed up one at a time.
- Configuration: a path that would be read wrongly is refused with exit 2 and its key named: a relative path, a `.`
  or `..` segment, a control character (a single backslash in JSON), two separators in a row, a `\\?\` path with
  forward slashes, two roots of one key that overlap, a library root and a backup root that overlap, and a
  `photo_root` or any root inside the tool folder.
- Catalogs: `catalogs` names each catalog it could not read and why, and the reason is stored and shown in the report
  (#10). A catalog missing when it is copied is stored unreadable instead of empty (#34), and a `-wal` file that
  cannot be read marks only its own catalog (#35).
- Partial roots: `inventory`, `verify` and `backup-plan` name each path that could not be read and say how to cure it,
  and say when a scan did not finish. `verify <folder>` takes any spelling of the folder and names the partial root
  under or above it.
- `copies` says to run `catalogs` again, or to add an unreadable catalog to `excluded_catalogs`, when catalog coverage
  is incomplete.
- Tests: CI runs the tests verbosely and the relative-path cases run on any drive (#13).

## 0.1.0 - 2026-11-25

First release.

- Five phases: inventory and report, backup, reject check, unrecorded copies, and offload.
- Windows only.
- Tested on Lightroom Classic catalogs of six format numbers: 0600008, 0700003, 1303001, 1400000, 1500000 and 1504001.
- No dependency: the Python 3.13 standard library only.
