"""Minimal JPEG EXIF reader (standard library only).

Extracts the capture date from a JPEG file: EXIF DateTimeOriginal
(tag 0x9003 in the Exif IFD), falling back to the IFD0 DateTime
(tag 0x0132). Returns a naive datetime, or None on any problem --
malformed files must never crash a run.
"""

import struct
from datetime import datetime

_EXIF_HEADER = b"Exif\x00\x00"


def jpeg_capture_date(path):
    """Return the EXIF capture datetime of a JPEG, or None."""
    try:
        with open(path, "rb") as fh:
            data = fh.read(1024 * 1024)  # EXIF lives near the start
    except OSError:
        return None
    return jpeg_capture_date_from_bytes(data)


def jpeg_capture_date_from_bytes(data):
    """Parse EXIF capture date out of raw JPEG bytes, or None."""
    try:
        return _parse(data)
    except Exception:
        return None


def tiff_capture_date(tiff):
    """Parse the capture date out of a raw TIFF/EXIF block, or None.

    Shared by the JPEG reader above and the HEIF reader in
    containers.py, where the same TIFF block travels as a metadata
    item instead of inside a JPEG segment.
    """
    try:
        return _parse_tiff(tiff)
    except Exception:
        return None


def _parse(data):
    if len(data) < 4 or data[0:2] != b"\xff\xd8":  # SOI
        return None
    pos = 2
    while pos + 4 <= len(data):
        if data[pos] != 0xFF:
            return None
        marker = data[pos + 1]
        if marker == 0xDA or marker == 0xD9:  # SOS / EOI: no more segments
            return None
        seg_len = struct.unpack(">H", data[pos + 2 : pos + 4])[0]
        if seg_len < 2:
            return None
        seg = data[pos + 4 : pos + 2 + seg_len]
        if marker == 0xE1 and seg[:6] == _EXIF_HEADER:
            return _parse_tiff(seg[6:])
        pos += 2 + seg_len
    return None


def _parse_tiff(tiff):
    if len(tiff) < 8:
        return None
    endian = tiff[0:2]
    if endian == b"II":
        fmt = "<"
    elif endian == b"MM":
        fmt = ">"
    else:
        return None
    if struct.unpack(fmt + "H", tiff[2:4])[0] != 42:
        return None
    ifd0_off = struct.unpack(fmt + "I", tiff[4:8])[0]
    tags0 = _read_ifd(tiff, ifd0_off, fmt)
    # DateTimeOriginal lives in the Exif IFD, pointed to by tag 0x8769.
    result = None
    exif_off = tags0.get(0x8769)
    if isinstance(exif_off, int):
        exif_tags = _read_ifd(tiff, exif_off, fmt)
        result = _ascii_value(tiff, exif_tags, 0x9003, fmt)
    if result is None:
        result = _ascii_value(tiff, tags0, 0x0132, fmt)  # IFD0 DateTime
    return _parse_exif_datetime(result)


def _read_ifd(tiff, offset, fmt):
    """Return {tag: raw_value} for one IFD; values are ints for SHORT/LONG,
    or (type, count, value_field_bytes) tuples left for the caller."""
    tags = {}
    if offset + 2 > len(tiff):
        return tags
    count = struct.unpack(fmt + "H", tiff[offset : offset + 2])[0]
    for i in range(count):
        entry = offset + 2 + i * 12
        if entry + 12 > len(tiff):
            break
        tag, typ, num = struct.unpack(fmt + "HHI", tiff[entry : entry + 8])
        field = tiff[entry + 8 : entry + 12]
        if typ == 3 and num == 1:  # SHORT inline
            tags[tag] = struct.unpack(fmt + "H", field[0:2])[0]
        elif typ == 4 and num == 1:  # LONG inline
            tags[tag] = struct.unpack(fmt + "I", field)[0]
        else:
            tags[tag] = (typ, num, field)
    return tags


def _ascii_value(tiff, tags, tag, fmt):
    raw = tags.get(tag)
    if not isinstance(raw, tuple):
        return None
    typ, num, field = raw
    if typ != 2 or num == 0:  # ASCII
        return None
    if num <= 4:
        data = field[:num]
    else:
        off = struct.unpack(fmt + "I", field)[0]
        if off + num > len(tiff):
            return None
        data = tiff[off : off + num]
    try:
        return data.split(b"\x00")[0].decode("ascii").strip()
    except UnicodeDecodeError:
        return None


def _parse_exif_datetime(text):
    if not text:
        return None
    try:
        dt = datetime.strptime(text, "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None
    if dt.year < 1990 or dt.year > 2100:
        return None
    return dt
