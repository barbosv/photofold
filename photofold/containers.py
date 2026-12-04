"""Minimal QuickTime/MP4 and HEIF container date readers (stdlib only).

JPEG EXIF lives in exif.py; this module covers the two container
families whose embedded capture dates photofold needs next:

* Videos (.mov/.mp4/.m4v): the movie header box (moov/mvhd) carries a
  creation_time counted in seconds since 1904-01-01 UTC. It is read by
  walking the box structure with seeks, so even a huge video costs a
  few small reads.
* HEIC/HEIF images: the capture date is an EXIF block stored as a
  metadata item inside the `meta` box, located through the item info
  (iinf) and item location (iloc) boxes, and parsed with the same TIFF
  reader as JPEG EXIF. When a file's container cannot be parsed that
  way, the macOS `sips` tool is asked for its `creation` value instead
  -- the same kind of single-purpose seam visual.py uses for decoding.
  On other systems, or when sips fails, there is no fallback.

Every function returns a naive local datetime or None; malformed
containers must never crash a run.
"""

import os
import shutil
import struct
import subprocess
import sys
from datetime import datetime, timedelta, timezone

from . import exif

_MAC_EPOCH = datetime(1904, 1, 1, tzinfo=timezone.utc)

# An Exif item is small; cap item reads so a pathological iloc cannot
# make a run stream an entire file through memory.
_MAX_ITEM_BYTES = 32 * 1024 * 1024
# The fallback scan only needs an item's first bytes (offset + TIFF).
_MAX_SCAN_BYTES = 1024 * 1024


# -- generic box walking -------------------------------------------------

def _iter_boxes(fh, start, end):
    """Yield (box_type, content_start, content_end) for the boxes in
    fh[start:end]. Sizes are big-endian; size 1 means a 64-bit large
    size follows the type, size 0 means the box runs to `end`."""
    pos = start
    while pos + 8 <= end:
        fh.seek(pos)
        header = fh.read(8)
        if len(header) < 8:
            return
        size, box_type = struct.unpack(">I4s", header)
        header_size = 8
        if size == 1:
            raw = fh.read(8)
            if len(raw) < 8:
                return
            size = struct.unpack(">Q", raw)[0]
            header_size = 16
        elif size == 0:
            size = end - pos
        if size < header_size or pos + size > end:
            return
        yield box_type, pos + header_size, pos + size
        pos += size


def _read_box(fh, start, end):
    fh.seek(start)
    return fh.read(end - start)


def _plausible(dt):
    """Same sanity window the EXIF reader applies to its dates."""
    return dt is not None and 1990 <= dt.year <= 2100


# -- QuickTime / MP4 videos ------------------------------------------------

def video_capture_date(path):
    """Creation date from a video's mvhd box, or None."""
    try:
        with open(path, "rb") as fh:
            return _video_date(fh)
    except Exception:
        return None


def _video_date(fh):
    file_end = os.fstat(fh.fileno()).st_size
    for box_type, start, end in _iter_boxes(fh, 0, file_end):
        if box_type != b"moov":
            continue
        for child_type, cstart, cend in _iter_boxes(fh, start, end):
            if child_type == b"mvhd":
                return _parse_mvhd(_read_box(fh, cstart, cend))
    return None


def _parse_mvhd(data):
    """Creation time from an mvhd box body (version/flags included).

    The stored value is seconds since 1904-01-01 UTC; it is converted
    through the Unix timestamp so the result is a naive *local*
    datetime, matching the rest of the tool.
    """
    if len(data) < 4:
        return None
    version = data[0]
    if version == 1:
        if len(data) < 12:
            return None
        created = struct.unpack(">Q", data[4:12])[0]
    elif version == 0:
        if len(data) < 8:
            return None
        created = struct.unpack(">I", data[4:8])[0]
    else:
        return None
    if created == 0:
        return None
    try:
        moment = _MAC_EPOCH + timedelta(seconds=created)
        local = datetime.fromtimestamp(moment.timestamp())
    except (OverflowError, OSError, ValueError):
        return None
    return local if _plausible(local) else None


# -- HEIC / HEIF images ------------------------------------------------------

def heic_capture_date(path):
    """EXIF capture date of a HEIC/HEIF image, or None.

    Pure-Python container parse first; when that yields nothing, fall
    back to `sips_creation_date` (the monkeypatchable sips seam).
    """
    try:
        with open(path, "rb") as fh:
            dt = _heif_date(fh)
    except Exception:
        dt = None
    if dt is not None:
        return dt
    return sips_creation_date(path)


def sips_creation_date(path):
    """Capture date reported by the macOS `sips` tool, or None.

    This is the one function here that shells out; tests monkeypatch
    it to simulate a Mac (the same pattern visual.py uses).
    """
    if sys.platform != "darwin" or shutil.which("sips") is None:
        return None
    try:
        result = subprocess.run(
            ["sips", "-g", "creation", path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except OSError:
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        key, _, value = line.partition(":")
        if key.strip() != "creation":
            continue
        try:
            dt = datetime.strptime(value.strip(), "%Y:%m:%d %H:%M:%S")
        except ValueError:
            return None
        return dt if _plausible(dt) else None
    return None


def _heif_date(fh):
    file_end = os.fstat(fh.fileno()).st_size
    for box_type, start, end in _iter_boxes(fh, 0, file_end):
        if box_type == b"meta":
            # meta is a full box: 4 bytes of version/flags come first.
            return _parse_meta(fh, start + 4, end, file_end)
    return None


def _parse_meta(fh, start, end, file_end):
    item_types = {}
    locations = {}
    idat_range = None
    for box_type, cstart, cend in _iter_boxes(fh, start, end):
        if box_type == b"iinf":
            item_types = _parse_iinf(_read_box(fh, cstart, cend))
        elif box_type == b"iloc":
            locations = _parse_iloc(_read_box(fh, cstart, cend))
        elif box_type == b"idat":
            idat_range = (cstart, cend)
    if not locations:
        return None
    exif_id = None
    for item_id, item_type in item_types.items():
        if item_type == b"Exif":
            exif_id = item_id
            break
    if exif_id is not None and exif_id in locations:
        data = _read_item(fh, locations[exif_id], idat_range, file_end)
        dt = _exif_item_date(data)
        if dt is not None:
            return dt
    # Files whose iinf predates item types (or omits the Exif entry)
    # can still be read: try every other located item and keep the
    # first that parses as an Exif block. The TIFF magic check in
    # _exif_item_date makes a false positive implausible.
    for item_id, location in locations.items():
        if item_id == exif_id:
            continue
        data = _read_item(fh, location, idat_range, file_end,
                          limit=_MAX_SCAN_BYTES)
        dt = _exif_item_date(data)
        if dt is not None:
            return dt
    return None


def _parse_iinf(data):
    """{item_ID: item_type or None} from an iinf box body."""
    items = {}
    if len(data) < 6:
        return items
    if data[0] == 0:  # entry_count is 16-bit in version 0, else 32-bit
        pos = 4 + 2
    else:
        if len(data) < 8:
            return items
        pos = 4 + 4
    end = len(data)
    while pos + 8 <= end:
        size, box_type = struct.unpack(">I4s", data[pos : pos + 8])
        header_size = 8
        if size == 1:
            if pos + 16 > end:
                break
            size = struct.unpack(">Q", data[pos + 8 : pos + 16])[0]
            header_size = 16
        elif size == 0:
            size = end - pos
        if size < header_size or pos + size > end:
            break
        if box_type == b"infe":
            parsed = _parse_infe(data[pos + header_size : pos + size])
            if parsed is not None:
                items[parsed[0]] = parsed[1]
        pos += size
    return items


def _parse_infe(data):
    """(item_ID, item_type or None) from an infe box body, or None."""
    if len(data) < 6:
        return None
    item_id = struct.unpack(">H", data[4:6])[0]
    if data[0] not in (2, 3):
        # Versions 0/1 carry no item_type; the caller falls back to
        # trying every located item.
        return (item_id, None)
    if len(data) < 12:
        return None
    return (item_id, data[8:12])


def _uint(data, pos, size):
    """Big-endian unsigned int of `size` bytes (0 bytes means 0)."""
    if size == 0:
        return 0
    return int.from_bytes(data[pos : pos + size], "big")


def _parse_iloc(data):
    """{item_ID: (construction_method, base_offset, [(offset, length)])}
    from an iloc box body. Items with an external data reference are
    omitted -- their bytes do not live in this file."""
    items = {}
    if len(data) < 6:
        return items
    version = data[0]
    offset_size = data[4] >> 4
    length_size = data[4] & 0x0F
    base_offset_size = data[5] >> 4
    index_size = (data[5] & 0x0F) if version in (1, 2) else 0
    pos = 6
    if version < 2:
        if pos + 2 > len(data):
            return items
        count = struct.unpack(">H", data[pos : pos + 2])[0]
        pos += 2
        id_size = 2
    else:
        if pos + 4 > len(data):
            return items
        count = struct.unpack(">I", data[pos : pos + 4])[0]
        pos += 4
        id_size = 4
    for _ in range(count):
        try:
            item_id = _uint(data, pos, id_size)
            pos += id_size
            if version in (1, 2):
                method = struct.unpack(">H", data[pos : pos + 2])[0]
                pos += 2
            else:
                method = 0
            ref_index = struct.unpack(">H", data[pos : pos + 2])[0]
            pos += 2
            base_offset = _uint(data, pos, base_offset_size)
            pos += base_offset_size
            extent_count = struct.unpack(">H", data[pos : pos + 2])[0]
            pos += 2
            extents = []
            for _ in range(extent_count):
                if version in (1, 2) and index_size > 0:
                    pos += index_size  # extent_index, not needed here
                off = _uint(data, pos, offset_size)
                pos += offset_size
                length = _uint(data, pos, length_size)
                pos += length_size
                extents.append((off, length))
        except (struct.error, IndexError):
            break
        if ref_index == 0:
            items[item_id] = (method, base_offset, extents)
    return items


def _read_item(fh, location, idat_range, file_end, limit=_MAX_ITEM_BYTES):
    """Assemble an item's bytes from its iloc extents, or None.

    construction_method 0 reads at base_offset + extent_offset in the
    file; method 1 reads inside the meta box's idat box; anything else
    (e.g. data inherited from another item) is unsupported.
    """
    method, base_offset, extents = location
    if method not in (0, 1):
        return None
    chunks = []
    total = 0
    for off, length in extents:
        if method == 0:
            absolute = base_offset + off
            available = file_end - absolute
        else:
            if idat_range is None:
                return None
            absolute = idat_range[0] + off
            available = idat_range[1] - absolute
        if absolute < 0 or available <= 0:
            return None
        if length == 0:  # extent runs to the end of its resource
            length = available
        length = min(length, available, limit - total)
        if length <= 0:
            break
        fh.seek(absolute)
        chunk = fh.read(length)
        if len(chunk) != length:
            return None
        chunks.append(chunk)
        total += length
        if total >= limit:
            break
    return b"".join(chunks)


def _exif_item_date(data):
    """TIFF capture date from an Exif item's bytes, or None.

    The item starts with a 4-byte offset to its TIFF header; writers
    disagree on whether that offset counts from the start of the item
    or from just after the field, so every plausible position is
    tried and validated against the TIFF magic before parsing.
    """
    if not data or len(data) < 8:
        return None
    offset = struct.unpack(">I", data[0:4])[0]
    for pos in (4 + offset, offset, 4):
        if pos < 0 or pos + 4 > len(data):
            continue
        head = data[pos : pos + 4]
        if head in (b"II\x2a\x00", b"MM\x00\x2a"):
            return exif.tiff_capture_date(data[pos:])
    return None
