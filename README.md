<p align="center"><picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/pterw/lrclean/main/docs/assets/lrclean-logo-dark.svg">
  <img src="https://raw.githubusercontent.com/pterw/lrclean/main/docs/assets/lrclean-logo-light.svg" alt="LrClean" width="420">
</picture></p>

<p align="center"><strong>Free a full photo drive without losing a photo or breaking a Lightroom Classic catalog.</strong></p>

<p align="center">
<a href="https://github.com/pterw/lrclean/actions/workflows/ci.yml"><img src="https://github.com/pterw/lrclean/actions/workflows/ci.yml/badge.svg" alt="CI"></a> <a href="https://github.com/pterw/lrclean/releases/latest"><img src="https://img.shields.io/github/v/release/pterw/lrclean" alt="Latest release"></a> <img src="https://img.shields.io/badge/python-3.13-blue" alt="Python 3.13">
<img src="https://img.shields.io/badge/platform-Windows-blue" alt="Windows"> <img src="https://img.shields.io/badge/dependencies-none-brightgreen" alt="No dependencies"> <a href="https://github.com/pterw/lrclean/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="MIT"></a>
</p>

<p align="center">
<a href="#what-it-is">What it is</a> · <a href="#how-it-keeps-your-photos-safe">Safety</a> · <a href="#quick-start">Quick start</a> · <a href="#the-phases">Phases</a> · <a href="#before-a-real-run">Before a real run</a> · <a href="#tested-with">Tested with</a> · <a href="#limits-and-the-rest">Limits</a> · <a href="https://github.com/pterw/lrclean/blob/main/docs/guide.md">Guide</a>
</p>

## What it is

`lrclean` is a command-line tool that finds the files on a full drive that one large Lightroom Classic catalog, and
many small per-shoot catalogs, point at. It reads copies of the catalogs, never the originals. It copies every folder
in your photo library that holds a photo or a video to two archive drives and verifies each copy byte for byte. It
decides, file by file and with the evidence written down, which rejects and which byte-identical unrecorded copies can
leave the disk. It then moves them off in two steps, the first reversible. Lightroom's own duplicate finder only sees
photos in the open catalog; nothing in Lightroom compares the files on disk with several catalogs and with the backups
at once, and that is the gap this tool fills.

**Who it is for:** a photographer with a backlog of raw files and JPEGs, many catalogs, duplicates across them, and a
full drive.

## How it keeps your photos safe

- **Catalogs are never written.** They are copied and read there; removing a photo from a catalog is done by you,
  in Lightroom.
- **Nothing leaves the drive without a verified copy on each of two archive volumes** (separate drive letters and
  volume serials; that they are separate physical drives is yours to check, see
  [Before a real run](#before-a-real-run)).
- **Every removal is from a list approved by its SHA-256.**
- **Every removal is staged first, and `undo` works until the `purge`.**
- **Online-only placeholders are never opened.**

The rules in full are in [the guide](https://github.com/pterw/lrclean/blob/main/docs/guide.md#the-rules-in-detail).

## Quick start

Windows, Python 3.13.

```
pipx install lrclean
```

Make a tool folder outside your photo folders, on the same drive as your photos. Make a `work` folder inside it, and
write `work/config.json` there. These are the nine required keys, with made-up values (`archive_roots`, two folders on
two archive drives, is added before the backup phase). Give the real folders: every command but `undo` refuses (exit 2)
a configured root that it reads and that is itself a junction, symbolic link or mount point, naming the link and its
target.

```json
{
  "library_roots": ["C:\\"],
  "photo_root": "C:\\Photos",
  "catalog_roots": ["C:\\Photos"],
  "backup_roots": ["E:\\Old-backup"],
  "live_catalog": "C:\\Photos\\Main\\Main.lrcat",
  "old_states": [],
  "excluded_catalogs": [],
  "exclude": ["C:\\System Volume Information"],
  "group_depth": 1
}
```

A whole system drive has folders that a user without administrator rights cannot list. When `inventory` cannot
read a path, it names the path and marks the root's scan partial. Add the unreadable subfolder (for a file, the
folder that holds it) to `exclude` in `work/config.json`, then run `inventory` again. Excluding a root does not
help: move a file lying directly in a root into a subfolder and exclude that folder, make an unlistable root
readable, or remove that root from the configuration.

`hash`, `verify` and the report's verdicts skip file rows from partial scans. `backup-plan` needs at least one
complete library scan and walks `photo_root` directly. `rejects` selects rejects from the catalogs and uses hashes
only from complete library scans when looking for twins.

`--base` defaults to the current folder, so run from the tool folder or put `--base <tool folder>` before the
command: `lrclean --base <tool folder> report`. `lrclean --version` prints the version. Close Lightroom, then run the
read-only report. It writes only inside the tool folder (`work/` and `out/`). `catalogs` creates the work database; a
command that reads it refuses (exit 4) until it exists, and says to run `catalogs` first:

```
lrclean catalogs
lrclean inventory
lrclean hash
lrclean report
```

Read `out/summary.md` first. It gives counts per section. The numbered CSV files beside it hold the details.
[The guide](https://github.com/pterw/lrclean/blob/main/docs/guide.md#report-files) says what each one lists. Every key and command is in
[the guide](https://github.com/pterw/lrclean/blob/main/docs/guide.md#configuration-workconfigjson) too.

To upgrade, read [the upgrade steps](https://github.com/pterw/lrclean/blob/main/docs/guide.md#upgrading-to-017) first. Then run `pipx upgrade lrclean` and follow
them.

## The phases

Each is its own phase; the step-by-step is in [the guide](https://github.com/pterw/lrclean/blob/main/docs/guide.md#the-process-end-to-end).

1. **Report.** Reads every catalog under `catalog_roots` (from copies), walks the photo drive, hashes files and reports
   what each file is.
2. **Backup.** Copies every photo and video folder under `photo_root` to two archive drives from a list you approve, and
   verifies every copy.
   `backup-plan` refuses if any archive drive is missing, or if two photo folders count as one (see the guide).
   `backup-run` refuses if its manifest's drive is missing.
3. **Reject check.** After you cull in Lightroom, decides which rejects can safely leave and writes a removal list.
4. **Unrecorded copies.** Lists byte-identical copies that no catalog records: a second removal list, in the same format.
5. **Offload.** `stage` (a reversible move into a staging folder, with `undo`), then `purge` (a permanent delete, after everything is checked again).

## Before a real run

Check each of these points before you start:

- Lightroom is closed, and the sync client is stopped. `catalogs`, `stage` and `purge` refuse to run while Lightroom
  runs; the other commands do not check.
- The archive drives are identified by label and serial, and are two separate physical drives.
- `catalogs`, `inventory`, `hash` and `backup-verify` were run again just before this run, with both archive drives
  connected.
- `catalog_roots` is compared with the drives and folders you use.
- No junction or substituted drive points into `photo_root` from a path a catalog root uses.
- The list's configuration is not edited between `copies` and the last `stage`.
- Before `stage`, run `inventory` and `report`, and keep a copy of `out/08_missing.csv`: the photos and sidecars that
  the main catalog records and that are missing. After each `stage --apply`, run `inventory` and `report` again and
  compare the new list with your copy: only the files you staged are new in it. If another path is new, stop and look
  before you go on.

## Tested with

Windows 11 and Python 3.13. The catalog format numbers the work database has recorded so far are six: 0600008,
0700003, 1303001, 1400000, 1500000 and 1504001 (an example from one library). Older formats are untested, not known
to fail.

## Working with an AI assistant and the Lightroom plug-in

[`AGENTS.md`](https://github.com/pterw/lrclean/blob/main/AGENTS.md) holds the rules for an AI assistant that works on the code.

On the first library, a third-party Lightroom plug-in (an MCP server; MIT) was used for work that is otherwise done
by hand, photo by photo: flagging duplicates as rejects only after every catalog had been checked for develop work
and picks; giving both copies of a duplicate the union of their keywords; and removing the records of purged files
from the per-shoot catalogs by id, each write proved by counts before and after.

- `lrclean` never needs the plug-in and never talks to it.
- When it is used, previews and metadata go to the model: pin a version that has been read, and keep removals behind
  a confirmation.

## Limits and the rest

- `purge` cannot be undone: only the two archive copies remain.
- A sync client deletes the cloud copy of a file that is moved out of a synced folder.
- At most one `stage --apply`, `undo --apply` or `purge --apply` runs in one tool folder on this computer at a
  time. A second mover apply is refused with exit 6 and changes nothing: let the active run finish and check the
  batch before trying again. Dry runs do not reserve the folder; older versions, other computers, the same tool
  folder reached under two volume numbers (for example directly and through a share that reports another number),
  a replaced work folder during a run, separate tool folders on the same library and external programs are not
  coordinated.
- Windows only.
- `stage` works only when `photo_root` and the tool folder are on NTFS volumes. It refuses exFAT, FAT32 and a volume it
  cannot identify (exit 2, #19). The archive drives can have another file system.
- Lightroom's catalog format is private; a future version could change the tables the tool reads.

How long a pass takes depends on the drives and on how much is read again; the guide's
[Limits](https://github.com/pterw/lrclean/blob/main/docs/guide.md#limits) gives one example. Roadmap: the [milestones](https://github.com/pterw/lrclean/milestones).
How it was built: [`docs/process/README.md`](https://github.com/pterw/lrclean/blob/main/docs/process/README.md). Licence: [MIT](https://github.com/pterw/lrclean/blob/main/LICENSE).
`lrclean` is an independent project, not made or endorsed by Adobe.
