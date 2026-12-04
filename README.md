# photofold

Organize photos and videos into `YYYY/Mon` folders, trashing duplicates.

photofold recursively scans a source folder for media files, works out each
file's capture date, and moves (or copies) it to
`<destination>/<YYYY>/<Mon>/<filename>` — e.g. `2017/Sep/IMG_0967.jpg`.
Content-identical duplicates are sent to the trash instead. Every run writes
a `photofold-<timestamp>.log` into the destination folder.

This is a clean-room rebuild of the original photofold 0.1.0, whose source
was lost. Its behavior was reverse-engineered from two surviving run logs
(see "Reverse-engineered behavior" below). Python 3 standard library only —
it runs on a stock Mac with no installs.

## Usage

```
photofold SOURCE... DESTINATION [--mode move|copy] [--dry-run] [--visual] [--log PATH]
photofold SOURCE... --output DESTINATION [same options]
```

* Several source folders may be given in one run (0.2.0): they are
  scanned in order and deduplicated against each other, so duplicates
  spanning folders are caught too. With `--output`/`-o`, every
  positional argument is a source; without it, the last positional
  argument is the destination.
* `SOURCE` and `DESTINATION` may be the same folder (in-place mode — this
  is how the original was used: it organized a whole external drive into
  year folders at the drive's own root). Nested layouts are also allowed
  (since 0.1.1): the source may sit inside the destination (e.g. a `TEMP`
  export folder on the target drive, filed into the drive root), and the
  destination may sit inside the source — in that case the destination
  tree is skipped during the scan so already-filed photos are not treated
  as source material.
* `--mode move` (default) moves files; `--mode copy` copies them and never
  trashes anything (duplicates are counted as skipped instead).
* `--dry-run` prints the planned `MOVE`/`TRASH` lines and a summary of
  planned counts, changing nothing. No log is written unless `--log PATH`
  is given.
* An existing destination file is never overwritten: if the target month
  folder already holds a file with identical content — under any name,
  including one filed by an earlier run — the incoming file is a
  duplicate; different content at the target name gets a ` (1)`,
  ` (2)`, … suffix.
* A file already sitting at exactly its target path is counted `skipped`.
* **Failures are reported, not just counted** (0.1.2). Any file that
  cannot be read, dated, moved, copied or trashed produces an
  `ERROR <path>: <reason>` line, printed live and written to the log, and
  the run continues with the next file. (The original wrote no error
  lines — see the accounting note below — which made a run with
  `errors=115` impossible to diagnose after the fact.)
* **Photos libraries are never scanned into** (0.1.2). A folder whose
  name ends in `.photoslibrary` is skipped entirely: its internals are
  managed by Photos.app, not source material, so a stray run against
  `~/Pictures` cannot pull in thumbnails and derivatives.
* **AppleDouble sidecars are ignored.** Files named `._<name>` — the
  resource-fork companions macOS writes on non-Apple filesystems such
  as exFAT — are metadata, never media: they are not scanned, counted,
  or filed.
* **Live Photos travel together** (0.1.2). An image and a video sharing
  a file stem in the same folder (e.g. `IMG_1234.heic` + `IMG_1234.mov`)
  are filed using the image's capture date for both, and if a name
  collision forces a ` (1)` suffix on one member, the other takes the
  same suffix so the pair keeps a shared stem. Duplicate handling stays
  per file: if one member is trashed as a duplicate, its twin already
  exists at the destination, and the other member still organizes.
* **`.aae` edit sidecars travel with their photo** (0.2.2). An `.aae`
  file holds one photo's edit adjustments and belongs to the media
  file sharing its stem in the same folder — for iPhoto-style
  originals, `IMG_O9732.aae` belongs to `IMG_9732`. It is filed in its
  photo's month folder under its own name, sharing the photo's
  collision suffix if there is one. A sidecar is never treated as a
  duplicate: unedited photos carry byte-identical empty `.aae` files,
  so identical content means nothing for a sidecar. An `.aae` whose
  photo is not in the run is filed on its own by the usual date rules.
* **HEIC and video dates come from inside the file** (0.2.1). A
  HEIC/HEIF image carries the same EXIF capture date as a JPEG, stored
  as a metadata item in its container, and a QuickTime/MP4 video
  (.mov/.mp4/.m4v) carries a container creation time; both are read
  directly and outrank the file name and modification time. (On a Mac,
  a HEIC the built-in parser cannot handle falls back to the `sips`
  creation value.) An export that stamps files with the export time
  therefore no longer drags a whole batch into the export month.
* Trashing is never a hard delete: on macOS the Finder is asked to trash
  the file (falling back to `~/.Trash`); elsewhere files go to a
  `.photofold-trash` folder inside the destination.
* `--visual` (0.2.0, macOS only) goes beyond byte-identical duplicates:
  images that are *visually* the same photo — a HEIC original and its
  JPEG export, a re-compressed copy — are grouped, and only the best
  copy is kept. The others are trashed in move mode (counted as skipped
  in copy mode) and logged as `TRASH ... (visual duplicate of ...)`.
  "Best" means most pixels first, then camera-original formats
  (HEIC/HEIF/TIFF over JPEG/PNG), then the larger file. Matching is
  deliberately conservative — two perceptual fingerprints (a gradient
  hash and an average hash) must *both* be very close, and when in doubt
  both copies are kept. Images are decoded with the macOS `sips` tool;
  on other systems, or when an image cannot be decoded, that image is
  simply never matched. Videos are never visually matched.

Run the tests with:

```
python3 -m unittest discover -s tests
```

## Reverse-engineered behavior

Evidence: two logs from the original tool — a test run over one folder
(1,509 files, 2026-09-07) and a full-drive run (94,074 files, 2026-09-08).
Everything below is derived from those logs; items marked **guess** could
not be observed and were filled in with the most sensible equivalent.

### Log format and the summary-count gaps

The log is: a 5-line header (`photofold 0.1.0`, `started:`, `source:`,
`destination:`, `mode:`), a blank line, entry lines, a blank line, and a
final `summary: scanned=N moved=N copied=N trashed=N skipped=N errors=N`.
The file name carries the run's *end* timestamp (the big run started
00:28:12; its log is named `...-021242.log`) and it is written into the
destination folder. Line endings are LF.

Operations run in **two phases**: every `TRASH` line precedes every `MOVE`
line in both logs, and a `TRASH` line's `(duplicate of ...)` path is the
keeper's *original* location — the keeper itself is then moved in phase 2.
So the original hashed everything first, trashed duplicates, then organized
the survivors.

The small log reconciles perfectly (1,375 MOVE + 134 TRASH = 1,509 scanned,
matching its summary). The big log does not:

| counter | summary | log lines | gap |
|---|---|---|---|
| moved   | 43,251  | 43,219    | +32 |
| trashed | 50,823  | 48,494    | +2,329 |
| errors  | 2,362   | (no error lines exist) | |

32 + 2,329 = 2,361 ≈ 2,362 errors, and moved + trashed = 94,074 = scanned
exactly. The only consistent reading: **counters were incremented when an
operation was decided, not when it succeeded; a failed operation counted
both in its category and in `errors`, and produced no log line** (the log
records successful operations only). The one residual error (2,362 vs
2,361) is most plausibly a failure outside move/trash decisions — e.g. an
unreadable directory during the walk. This rebuild reproduces that
accounting deliberately: directory walk errors increment `errors` only,
and failed file operations increment their category counter plus `errors`
with no log line. Per-file failures never abort a run. (This rebuild kept
the decided-counter accounting, but since 0.1.2 each failure also writes
an `ERROR <path>: <reason>` line; the summary line format is unchanged.)

### 1. Which files were scanned

Extensions observed across both logs (case-insensitive matching — `.JPG`,
`.PNG` etc. all appear): `.jpg .jpeg .png .gif .bmp .tiff .aae` and
`.mov .mp4 .m4v .avi .webm .3gp`. The `.aae` is an Apple photo-edit
sidecar; exactly one was moved, treated like any other media file.

`scanned` counts media files only: in both logs
scanned = moved + copied + trashed + skipped exactly, while the drive was
full of documents (`.doc`, `.pdf`, `.sql`, `.xlsx`) that appear in no entry
line. Non-media files are ignored entirely — not even counted as skipped.

No `.heic`, RAW (`.dng`/`.cr2`/`.nef`) or `.tif` files appear in the logs.
That may mean the original excluded them, or simply that this older drive
held none (**guess**). This rebuild additionally scans `.heic`/`.heif` and
`.tif`, because a photo organizer that ignores the iPhone's native format
would be useless today; the deviation is deliberate and confined to the
extension list.

### 2. Where the date comes from

Precedence, as implemented: **embedded capture date (EXIF
DateTimeOriginal for JPEG and HEIC/HEIF; container `creation_time` for
QuickTime/MP4 videos) → date in the file name → file modification
time.** The logs prove the first and last steps and the *relative*
order of EXIF vs. filename; the filename-vs-mtime order is
unobservable in the logs (see below).

* **EXIF beats the file name.** Files named `2015-08-25 NNN.JPG` split
  across destinations: low numbers landed in `2015/Aug`, higher numbers in
  `2015/Sep` — a shared name prefix cannot produce that split, per-file
  metadata can. `Vitor Oct 401.jpg` landed in `2013/May`. JPEGs sitting in
  pre-organized `YYYY/Mon` folders inside an old backup landed in exactly
  the same `YYYY/Mon` at the destination root, consistent with EXIF dates
  surviving from when they were first organized.
* **mtime is the final fallback.** One backup tree was copied onto the
  drive on 2026-09-07 (its folder timestamps show it). Every non-EXIF file
  in it — PNGs, BMPs, GIFs, album-art JPGs, 246 files in total — landed in
  `2026/Sep`, the copy month, and *every* 2026 destination in the run is
  Sep. Files without EXIF go by their modification time.
* **Filename dates are never *needed* to explain any of the 91,713 entry
  lines.** Date-named files in older trees (e.g. `2015-03-03 001.PNG` →
  `2015/Mar`) have mtimes from the same period, so filename and mtime
  agree. Whether the original parsed names at all is unprovable from the
  logs (**guess**). This rebuild parses them anyway (patterns like
  `IMG_20210704_...`, `IMG-20150825-WA....`, `2015-08-25 ...`,
  `Screenshot from 2016-06-02 ...`), ranked between EXIF and mtime: where
  a name date and an mtime genuinely disagree, the original's behavior is
  unknown and the name is the better signal for camera/phone files.
* Video container metadata (QuickTime `creation_time`) was apparently
  **not** parsed by the original (**guess** — the logs show videos
  behaving like mtime files, and there is no evidence the original read
  container atoms), and HEIC EXIF was likewise out of reach (the
  original's parser, like this rebuild's at first, read JPEG only).
  Since 0.2.1 this rebuild reads both — the `mvhd` creation time for
  .mov/.mp4/.m4v and the EXIF item inside HEIC/HEIF containers. That is
  a deliberate deviation from the original: an export that stamps mtime
  with the export time otherwise files every video and HEIC under the
  export month instead of the month it was shot, which real runs
  against Photos exports showed happening in bulk.

The destination layout is `<destination>/<YYYY>/<Mon3>/<filename>` with
fixed English month abbreviations (`Jan`…`Dec`).

### 3. What counts as a duplicate

Duplicates are **content-identical files**, not name matches: 2,157
`TRASH` pairs in the big log have completely different basenames
(`image1.jpeg` ≡ `2015-07-10 020.JPG`; `AlbumArt_{GUID}_Large.jpg` ≡
`Folder.jpg`), and pairs span different directories. The keeper is the
first copy encountered in walk order and is never itself trashed later
(no chains). There is no name preference: among same-name pairs the
keeper carries the ` (1)` suffix 18 times and the trashed file 4 times,
so walk order — not sorting — decides. This rebuild uses SHA-256 (the
original's hash algorithm is unknowable from logs; any strong content
hash reproduces the semantics) and the OS's natural walk order.

Name collisions at the destination with *different* content are resolved
with a ` (1)`, ` (2)`, … suffix (observed up to ` (9)`), preserving the
original extension's case.

### 4. Non-photo files

Untouched and uncounted (see §1). photofold only ever moved media.

### 5. Skipped

`skipped=0` in both runs — and uninformative: neither destination had any
pre-existing year folders (they were created during the runs), so nothing
*could* be in place. The sensible equivalent, implemented here: a file
already sitting at exactly its target path is skipped (not moved, not
trashed, no log line) (**guess**, by design).

### Other choices made where the logs are silent

* **Copy mode** is inferred from the `copied=` counter and `mode:` header
  field; only `mode: move` was observed. In copy mode this rebuild logs
  `COPY` lines (the original's verb is unobserved — **guess**) and counts
  duplicates as `skipped` rather than trashing them: a copy run must never
  delete anything.
* **Dry-run** did not demonstrably exist in the original (**guess**); here
  its summary reports the planned counts.
* A duplicate whose twin already sits at the destination path (possible
  when source ≠ destination) is trashed in move mode with the destination
  path as its `(duplicate of ...)` reference.

## Layout

```
photofold/
  __init__.py     version (0.2.0)
  __main__.py     python -m photofold
  cli.py          argument parsing, log writing
  core.py         scan / dedupe / organize / trash / stats
  dates.py        capture-date precedence
  exif.py         minimal stdlib JPEG EXIF reader
  visual.py       perceptual fingerprints for --visual (sips decoding)
tests/
  test_photofold.py
pyproject.toml
```
