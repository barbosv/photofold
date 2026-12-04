"""Capture-date resolution for media files.

Precedence (see README for the log evidence behind this):
  1. The embedded capture date: EXIF DateTimeOriginal for JPEG and
     HEIC/HEIF, the container creation_time for QuickTime/MP4 videos
  2. A date encoded in the file name (IMG_20210704_..., 2015-08-25 ..., ...)
  3. File modification time
"""

import os
import re
from datetime import datetime

from . import containers, exif

_JPEG_EXTS = {".jpg", ".jpeg"}
_HEIF_EXTS = {".heic", ".heif"}
_VIDEO_EXTS = {".mov", ".mp4", ".m4v"}

# Order matters: dashed/underscored dates first, then compact YYYYMMDD.
_NAME_PATTERNS = [
    re.compile(r"(?<!\d)(\d{4})[-_](\d{2})[-_](\d{2})(?!\d)"),
    re.compile(r"(?<!\d)(\d{4})(\d{2})(\d{2})(?!\d)"),
]


def filename_date(name):
    """Extract a plausible date from a file name, or None."""
    for pat in _NAME_PATTERNS:
        for m in pat.finditer(name):
            year, month, day = (int(g) for g in m.groups())
            if 1990 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31:
                try:
                    return datetime(year, month, day)
                except ValueError:
                    continue
    return None


def capture_date(path):
    """Best capture date for a media file (naive local datetime)."""
    ext = os.path.splitext(path)[1].lower()
    dt = None
    if ext in _JPEG_EXTS:
        dt = exif.jpeg_capture_date(path)
    elif ext in _HEIF_EXTS:
        dt = containers.heic_capture_date(path)
    elif ext in _VIDEO_EXTS:
        dt = containers.video_capture_date(path)
    if dt is not None:
        return dt
    dt = filename_date(os.path.basename(path))
    if dt is not None:
        return dt
    return datetime.fromtimestamp(os.path.getmtime(path))
