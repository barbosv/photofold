"""Core photofold engine: scan, dedupe, organize, log.

Behavior reverse-engineered from the original's run logs (see README.md):

  * Two phases, in this order: (1) duplicate trashing, (2) organizing.
    The log shows every TRASH line before every MOVE line, and a TRASH
    line's "duplicate of" path is the keeper's original (pre-move) path.
  * Duplicates are content-identical files (SHA-256 here). The first copy
    encountered in walk order is the keeper; it is never itself trashed.
  * Counters are incremented when an operation is *decided*. A failed
    operation also increments errors and writes no log line -- this is
    exactly how the original's summary could report more moves/trashes
    than the log has lines (43,251 decided vs 43,219 logged, etc.).
  * scanned counts media files only; non-media files are ignored entirely.
"""

import hashlib
import os
import shutil
import subprocess
import sys
from datetime import datetime

from . import __version__
from .dates import capture_date

# Extensions the original demonstrably handled (from its logs), matched
# case-insensitively. .heic/.heif/.tif are additions -- see README.
MEDIA_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".aae",
    ".heic", ".heif",
    ".mov", ".mp4", ".m4v", ".avi", ".webm", ".3gp",
}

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


def scan_media(source, stats, exclude=None):
    """Yield media file paths under source, in walk order.

    Unreadable directories count as errors (this is the most plausible
    source of the original's one residual, unexplained error).
    `exclude` is an absolute path pruned from the walk (the destination
    tree, when the destination sits inside the source).
    """
    def _onerror(_err):
        stats.errors += 1

    for root, dirs, files in os.walk(source, onerror=_onerror):
        dirs[:] = [
            d for d in dirs
            if d != TRASH_DIR_NAME
            and (exclude is None
                 or os.path.abspath(os.path.join(root, d)) != exclude)
        ]
        for name in files:
            path = os.path.join(root, name)
            if is_media(path):
                stats.scanned += 1
                yield path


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


class Runner:
    def __init__(self, source, destination, mode="move", dry_run=False,
                 trash_dir=None, emit=print):
        self.source = source
        self.destination = destination
        self.mode = mode
        self.dry_run = dry_run
        self.trash_dir = trash_dir
        self.emit = emit
        self.stats = Stats()
        self.lines = []  # log entry lines (TRASH lines, then MOVE lines)

    # -- logging ------------------------------------------------------
    def _log(self, line):
        self.lines.append(line)
        self.emit(line)

    # -- main ---------------------------------------------------------
    def run(self):
        files = list(scan_media(self.source, self.stats,
                                exclude=scan_exclude_for(self.source,
                                                         self.destination)))
        hashes = {}   # sha256 -> keeper path (original location)
        keepers = []  # (path, hash) in walk order
        # Phase 1: hash everything, trash duplicates.
        for path in files:
            try:
                digest = sha256_of(path)
            except OSError:
                self.stats.errors += 1
                continue
            if digest in hashes:
                self._trash_duplicate(path, hashes[digest])
            else:
                hashes[digest] = path
                keepers.append((path, digest))
        # Phase 2: organize the keepers.
        for path, digest in keepers:
            self._organize(path, digest)
        return self.stats

    def _trash_duplicate(self, path, keeper):
        if self.mode == "copy":
            # In copy mode duplicates are left alone and counted as skipped.
            self.stats.skipped += 1
            return
        self.stats.trashed += 1  # decided; failure adds an error, no line
        if self.dry_run:
            self._log("TRASH {}  (duplicate of {})".format(path, keeper))
            return
        try:
            trash_file(path, self.destination, self.trash_dir)
        except OSError:
            self.stats.errors += 1
            return
        self._log("TRASH {}  (duplicate of {})".format(path, keeper))

    def _organize(self, path, digest):
        try:
            dt = capture_date(path)
        except OSError:
            self.stats.errors += 1
            return
        target_dir = os.path.join(
            self.destination, "{:04d}".format(dt.year), MONTH_ABBR[dt.month - 1]
        )
        target = os.path.join(target_dir, os.path.basename(path))
        if os.path.abspath(path) == os.path.abspath(target):
            self.stats.skipped += 1  # already exactly where it belongs
            return
        if os.path.exists(target):
            # Occupied: identical content means this is a duplicate of the
            # file already at the destination; different content collides.
            try:
                same = sha256_of(target) == digest
            except OSError:
                same = False
            if same:
                self._trash_duplicate(path, target)
                return
            target = self._suffixed(target_dir, os.path.basename(path))
        if self.mode == "move":
            self.stats.moved += 1
        else:
            self.stats.copied += 1
        if self.dry_run:
            self._log_op(path, target)
            return
        try:
            os.makedirs(target_dir, exist_ok=True)
            if self.mode == "move":
                shutil.move(path, target)
            else:
                shutil.copy2(path, target)
        except OSError:
            self.stats.errors += 1
            return
        self._log_op(path, target)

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
