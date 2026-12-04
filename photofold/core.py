"""Core photofold engine: scan, dedupe, organize, log.

Behavior reverse-engineered from the original's run logs (see README.md):

  * Two phases, in this order: (1) duplicate trashing, (2) organizing.
    The log shows every TRASH line before every MOVE line, and a TRASH
    line's "duplicate of" path is the keeper's original (pre-move) path.
  * Duplicates are content-identical files (SHA-256 here). The first copy
    encountered in walk order is the keeper; it is never itself trashed.
  * Counters are incremented when an operation is *decided*. A failed
    operation also increments errors -- this is exactly how the original's
    summary could report more moves/trashes than the log has lines
    (43,251 decided vs 43,219 logged, etc.). Since 0.1.2 a failure also
    writes an ERROR line naming the file and the reason; the original
    wrote no error lines, leaving its failures undiagnosable.
  * scanned counts media files only; non-media files are ignored entirely.
  * Directories whose name ends in .photoslibrary are never descended
    into (0.1.2): a Photos library's internals are not source material.
  * Files named ._<name> (AppleDouble sidecars, written by macOS on
    non-Apple filesystems) are never treated as media: they are
    metadata companions, and they vanish with their real file when it
    is moved, so counting them only manufactures phantom errors.
  * Organizing checks the whole target month folder for identical
    content, not just the same name, so a photo filed by an earlier
    run is recognized as a duplicate even under a different name.
  * With --visual (0.2.0), a phase between dedupe and organizing groups
    images that are visually the same photo (see visual.py) and keeps
    only the best copy of each group. Several source folders may be
    scanned in one run and are deduplicated against each other.
"""

import hashlib
import os
import shutil
import subprocess
import sys
from datetime import datetime

from . import __version__, visual
from .dates import capture_date

# Extensions the original demonstrably handled (from its logs), matched
# case-insensitively. .heic/.heif/.tif are additions -- see README.
MEDIA_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".aae",
    ".heic", ".heif",
    ".mov", ".mp4", ".m4v", ".avi", ".webm", ".3gp",
}

IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff",
    ".heic", ".heif",
}

VIDEO_EXTENSIONS = {".mov", ".mp4", ".m4v", ".avi", ".webm", ".3gp"}

MONTH_ABBR = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

TRASH_DIR_NAME = ".photofold-trash"


class Stats:
    def __init__(self):
        self.scanned = 0
        self.moved = 0
        self.copied = 0
        self.trashed = 0
        self.skipped = 0
        self.errors = 0

    def summary_line(self):
        return (
            "summary: scanned={0.scanned} moved={0.moved} copied={0.copied} "
            "trashed={0.trashed} skipped={0.skipped} errors={0.errors}"
        ).format(self)


def sha256_of(path, chunk_size=1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            h.update(chunk)
    return h.hexdigest()


def is_media(path):
    return os.path.splitext(path)[1].lower() in MEDIA_EXTENSIONS


def is_image(path):
    return os.path.splitext(path)[1].lower() in IMAGE_EXTENSIONS


def is_video(path):
    return os.path.splitext(path)[1].lower() in VIDEO_EXTENSIONS


def _error_reason(err):
    """Short human-readable reason for a failure (for ERROR lines)."""
    return getattr(err, "strerror", None) or str(err)


def scan_media(source, stats, exclude=None, on_error=None):
    """Yield media file paths under source, in walk order.

    Unreadable directories count as errors (this is the most plausible
    source of the original's one residual, unexplained error); when
    `on_error` is given it is called with the OSError instead, so the
    caller can log it. `exclude` is an absolute path pruned from the
    walk (the destination tree, when the destination sits inside the
    source). Directories ending in .photoslibrary are never entered,
    and AppleDouble sidecar files (._*) are never yielded.
    """
    def _onerror(err):
        if on_error is not None:
            on_error(err)
        else:
            stats.errors += 1

    for root, dirs, files in os.walk(source, onerror=_onerror):
        dirs[:] = [
            d for d in dirs
            if d != TRASH_DIR_NAME
            and not d.lower().endswith(".photoslibrary")
            and (exclude is None
                 or os.path.abspath(os.path.join(root, d)) != exclude)
        ]
        for name in files:
            if name.startswith("._"):
                continue  # AppleDouble sidecar: metadata, never media
            path = os.path.join(root, name)
            if is_media(path):
                stats.scanned += 1
                yield path


def find_live_pairs(paths):
    """Find Live Photo pairs among `paths`.

    A pair is one image and one video sharing a file stem in the same
    folder (IMG_1234.heic + IMG_1234.mov). Returns a list of
    (image_path, video_path). Ambiguous stems (e.g. two images with the
    same stem) are not paired.
    """
    by_key = {}
    for path in paths:
        key = (os.path.dirname(path),
               os.path.splitext(os.path.basename(path))[0])
        by_key.setdefault(key, []).append(path)
    pairs = []
    for group in by_key.values():
        images = [p for p in group if is_image(p)]
        videos = [p for p in group if is_video(p)]
        if len(images) == 1 and len(videos) == 1:
            pairs.append((images[0], videos[0]))
    return pairs


def collision_free_path(path):
    """path, or 'name (1).ext', 'name (2).ext', ... if taken."""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 1
    while True:
        candidate = "{} ({}){}".format(stem, n, ext)
        if not os.path.exists(candidate):
            return candidate
        n += 1


def trash_file(path, destination, trash_dir=None):
    """Send a file to the trash. Never hard-deletes.

    macOS: Finder via osascript when available, else ~/.Trash.
    Other platforms: <destination>/.photofold-trash/.
    trash_dir (used by tests) overrides everything.
    """
    if trash_dir is not None:
        os.makedirs(trash_dir, exist_ok=True)
        shutil.move(path, collision_free_path(os.path.join(trash_dir, os.path.basename(path))))
        return
    if sys.platform == "darwin":
        if shutil.which("osascript"):
            script = 'tell application "Finder" to delete (POSIX file %s as alias)' % _applescript_quote(path)
            result = subprocess.run(
                ["osascript", "-e", script],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if result.returncode == 0:
                return
        home_trash = os.path.join(os.path.expanduser("~"), ".Trash")
        os.makedirs(home_trash, exist_ok=True)
        shutil.move(path, collision_free_path(os.path.join(home_trash, os.path.basename(path))))
        return
    fallback = os.path.join(destination, TRASH_DIR_NAME)
    os.makedirs(fallback, exist_ok=True)
    shutil.move(path, collision_free_path(os.path.join(fallback, os.path.basename(path))))


def _applescript_quote(path):
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _suffixed_name(name, n):
    """`name` with a ' (n)' collision suffix, or unchanged when n is 0."""
    if n == 0:
        return name
    stem, ext = os.path.splitext(name)
    return "{} ({}){}".format(stem, n, ext)


class Runner:
    def __init__(self, source, destination, mode="move", dry_run=False,
                 trash_dir=None, emit=print, visual=False):
        # `source` is one folder, or a list of folders scanned in order
        # and deduplicated against each other (0.2.0).
        if isinstance(source, (list, tuple)):
            self.sources = list(source)
        else:
            self.sources = [source]
        self.source = self.sources[0] if self.sources else source
        self.destination = destination
        self.mode = mode
        self.dry_run = dry_run
        self.trash_dir = trash_dir
        self.emit = emit
        self.visual = visual
        self.stats = Stats()
        self.lines = []  # log entry lines (TRASH lines, then MOVE lines)
        self._folder_cache = {}  # target dir -> [[path, size, digest|None]]

    # -- logging ------------------------------------------------------
    def _log(self, line):
        self.lines.append(line)
        self.emit(line)

    def _error(self, path, reason):
        """Count a failure and record it as an ERROR log line."""
        self.stats.errors += 1
        self._log("ERROR {}: {}".format(path, reason))

    def _scan_error(self, err):
        path = getattr(err, "filename", None) or "(unreadable folder)"
        self._error(path, _error_reason(err))

    # -- main ---------------------------------------------------------
    def run(self):
        files = []
        for source in self.sources:
            files.extend(scan_media(
                source, self.stats,
                exclude=scan_exclude_for(source, self.destination),
                on_error=self._scan_error))
        hashes = {}   # sha256 -> keeper path (original location)
        keepers = []  # (path, hash) in walk order
        # Phase 1: hash everything, trash duplicates.
        for path in files:
            try:
                digest = sha256_of(path)
            except OSError as err:
                self._error(path, _error_reason(err))
                continue
            if digest in hashes:
                self._trash_duplicate(path, hashes[digest])
            else:
                hashes[digest] = path
                keepers.append((path, digest))
        # Phase 1.5 (--visual): among the survivors, group images that
        # are visually the same photo and keep only the best copy.
        if self.visual:
            keepers = self._visual_dedupe(keepers)
        # Phase 2: organize the keepers. Live Photo pairs are filed
        # together, on the image's capture date; a pair member trashed
        # in phase 1 simply drops out, and its twin organizes on its own.
        digests = dict(keepers)
        partner = {}
        for image, video in find_live_pairs([p for p, _ in keepers]):
            partner[image] = video
            partner[video] = image
        done = set()
        for path, digest in keepers:
            if path in done:
                continue
            done.add(path)
            other = partner.get(path)
            if other is not None and other in digests:
                done.add(other)
                if is_image(path):
                    self._organize_pair(path, digest, other, digests[other])
                else:
                    self._organize_pair(other, digests[other], path, digest)
            else:
                self._organize(path, digest)
        return self.stats

    def _trash_duplicate(self, path, keeper, kind="duplicate"):
        if self.mode == "copy":
            # In copy mode duplicates are left alone and counted as skipped.
            self.stats.skipped += 1
            return
        self.stats.trashed += 1  # decided; failure adds an error, no TRASH line
        if self.dry_run:
            self._log("TRASH {}  ({} of {})".format(path, kind, keeper))
            return
        try:
            trash_file(path, self.destination, self.trash_dir)
        except (OSError, shutil.Error) as err:
            self._error(path, _error_reason(err))
            return
        self._log("TRASH {}  ({} of {})".format(path, kind, keeper))

    def _visual_dedupe(self, keepers):
        """Group visually identical images; keep the best of each group.

        Runs after byte-identical dedupe. Non-images and images that
        cannot be decoded are always kept. Returns the surviving
        keepers in their original order.
        """
        if not visual.sips_available():
            self.emit("photofold: --visual needs the macOS 'sips' tool; "
                      "continuing without visual duplicate detection")
            return keepers
        groups = []  # [(representative fingerprint, [(path, digest), ...])]
        for path, digest in keepers:
            if not is_image(path):
                continue
            fp = visual.fingerprint(path)
            if fp is None:
                continue  # undecodable: keep, never matched
            for rep_fp, members in groups:
                if visual.visually_same(fp, rep_fp):
                    members.append((path, digest))
                    break
            else:
                groups.append((fp, [(path, digest)]))
        dropped = set()
        for _rep_fp, members in groups:
            if len(members) < 2:
                continue
            keeper = max(members, key=lambda m: visual.keeper_rank(m[0]))
            for member in members:
                if member[0] != keeper[0]:
                    dropped.add(member[0])
                    self._trash_duplicate(member[0], keeper[0],
                                          kind="visual duplicate")
        return [(p, d) for p, d in keepers if p not in dropped]

    def _organize(self, path, digest):
        try:
            dt = capture_date(path)
        except OSError as err:
            self._error(path, _error_reason(err))
            return
        target_dir = os.path.join(
            self.destination, "{:04d}".format(dt.year), MONTH_ABBR[dt.month - 1]
        )
        target = os.path.join(target_dir, os.path.basename(path))
        if os.path.abspath(path) == os.path.abspath(target):
            self.stats.skipped += 1  # already exactly where it belongs
            return
        # Identical content already filed in this folder -- under any
        # name, by this run or an earlier one -- makes this a duplicate.
        dupe = self._folder_duplicate(path, target_dir, digest)
        if dupe is not None:
            self._trash_duplicate(path, dupe)
            return
        if os.path.exists(target):
            target = self._suffixed(target_dir, os.path.basename(path))
        self._place(path, target, digest)

    def _folder_entries(self, target_dir):
        """Cached listing of a destination folder: [path, size, digest]
        triples, the digest filled in lazily (None until hashed)."""
        if target_dir not in self._folder_cache:
            entries = []
            try:
                names = os.listdir(target_dir)
            except OSError:
                names = []
            for name in names:
                entry_path = os.path.join(target_dir, name)
                try:
                    if os.path.isfile(entry_path):
                        entries.append(
                            [entry_path, os.path.getsize(entry_path), None])
                except OSError:
                    continue
            self._folder_cache[target_dir] = entries
        return self._folder_cache[target_dir]

    def _folder_duplicate(self, path, target_dir, digest):
        """Path of a file already in `target_dir` whose content is
        identical to the incoming file's, or None. Only files with a
        matching byte size are hashed, and a file is never treated as
        a duplicate of itself."""
        try:
            size = os.path.getsize(path)
        except OSError:
            return None
        for entry in self._folder_entries(target_dir):
            if entry[1] != size:
                continue
            if os.path.abspath(entry[0]) == os.path.abspath(path):
                continue
            if entry[2] is None:
                try:
                    entry[2] = sha256_of(entry[0])
                except OSError:
                    continue
            if entry[2] == digest:
                return entry[0]
        return None

    def _organize_pair(self, image, image_digest, video, video_digest):
        """File a Live Photo pair together, on the image's capture date.

        Both members take the same collision suffix, if any, so the pair
        keeps a shared file stem at the destination.
        """
        try:
            dt = capture_date(image)
        except OSError as err:
            self._error(image, _error_reason(err))
            self._organize(video, video_digest)
            return
        target_dir = os.path.join(
            self.destination, "{:04d}".format(dt.year), MONTH_ABBR[dt.month - 1]
        )
        members = [(image, image_digest), (video, video_digest)]
        # A member whose content is already filed in this folder under
        # a *different* name is a duplicate and drops out; the other
        # member is then placed on its own (still on the image's date).
        # Same-name duplicates are left to the suffix logic below,
        # which already recognizes them via _pair_fits.
        remaining = []
        for path, digest in members:
            dupe = self._folder_duplicate(path, target_dir, digest)
            if (dupe is not None
                    and os.path.basename(dupe) != os.path.basename(path)):
                self._trash_duplicate(path, dupe)
            else:
                remaining.append((path, digest))
        members = remaining
        if not members:
            return
        n = 0
        while not self._pair_fits(target_dir, members, n):
            n += 1
        for path, digest in members:
            target = os.path.join(
                target_dir, _suffixed_name(os.path.basename(path), n))
            if os.path.abspath(path) == os.path.abspath(target):
                self.stats.skipped += 1  # already exactly where it belongs
            elif os.path.exists(target):
                # _pair_fits guaranteed identical content here.
                self._trash_duplicate(path, target)
            else:
                self._place(path, target, digest)

    def _pair_fits(self, target_dir, members, n):
        """True when suffix `n` works for both members: each target is
        free, is the member's own current path, or already holds the
        member's exact content (making the member a duplicate)."""
        for path, digest in members:
            target = os.path.join(
                target_dir, _suffixed_name(os.path.basename(path), n))
            if os.path.abspath(path) == os.path.abspath(target):
                continue
            if not os.path.exists(target):
                continue
            try:
                if sha256_of(target) == digest:
                    continue
            except OSError:
                pass
            return False
        return True

    def _place(self, path, target, digest=None):
        """Move or copy `path` to the decided `target`, and log it."""
        if self.mode == "move":
            self.stats.moved += 1
        else:
            self.stats.copied += 1
        if self.dry_run:
            self._log_op(path, target)
            return
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if self.mode == "move":
                shutil.move(path, target)
            else:
                shutil.copy2(path, target)
        except (OSError, shutil.Error) as err:
            self._error(path, _error_reason(err))
            return
        self._log_op(path, target)
        if digest is not None:
            # Keep the folder cache truthful: later files in this run
            # can match against the placed file without re-reading it.
            entries = self._folder_cache.get(os.path.dirname(target))
            if entries is not None:
                try:
                    entries.append(
                        [target, os.path.getsize(target), digest])
                except OSError:
                    pass

    def _suffixed(self, target_dir, name):
        stem, ext = os.path.splitext(name)
        n = 1
        while True:
            candidate = os.path.join(target_dir, "{} ({}){}".format(stem, n, ext))
            if not os.path.exists(candidate):
                return candidate
            n += 1

    def _log_op(self, src, dst):
        verb = "MOVE" if self.mode == "move" else "COPY"
        self._log("{} {} -> {}".format(verb, src, dst))


def scan_exclude_for(source, destination):
    """Folder to prune from the scan, or None.

    Nested layouts are allowed (since 0.1.1): the source may sit inside
    the destination (e.g. a TEMP export folder on the target drive), and
    the destination may sit inside the source. In the second case the
    destination tree is pruned from the scan so already-filed photos are
    not treated as source material. In-place mode (source == destination)
    prunes nothing: there, scanning the year folders is how files that
    are already in place get detected.
    """
    src = os.path.abspath(source)
    dst = os.path.abspath(destination)
    if dst.startswith(src + os.sep):
        return dst
    return None


def build_log_text(source, destination, mode, started, lines, stats):
    if isinstance(source, (list, tuple)):
        source = ", ".join(source)
    out = [
        "photofold {}".format(__version__),
        "started: {}".format(started.isoformat(timespec="seconds")),
        "source: {}".format(source),
        "destination: {}".format(destination),
        "mode: {}".format(mode),
        "",
    ]
    out.extend(lines)
    out.append("")
    out.append(stats.summary_line())
    return "\n".join(out) + "\n"


def default_log_path(destination, ended):
    name = "photofold-{}.log".format(ended.strftime("%Y%m%d-%H%M%S"))
    return os.path.join(destination, name)
