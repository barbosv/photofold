"""Visual (perceptual) duplicate detection -- macOS only, stdlib only.

Two files can be the same photo without being the same bytes: a HEIC
original and its JPEG export, or a re-compressed copy. Byte hashing
(core) cannot see those; a perceptual fingerprint can. Each image is
decoded to tiny grayscale thumbnails with the macOS `sips` tool and
fingerprinted twice -- a gradient hash (dHash) and an average hash
(aHash). Two images count as visual duplicates only when BOTH
fingerprints are very close; when in doubt, both are kept.

`sips` is the only external tool used, and only for decoding: all pixel
math and the BMP parsing are pure Python. On systems without `sips`
(non-macOS), decoding is unavailable and callers disable the feature.
Videos are never visually matched.
"""

import os
import shutil
import struct
import subprocess
import sys
import tempfile

# Fingerprint geometry: dHash compares horizontal neighbours on a 9x8
# grid (64 bits); aHash compares pixels against the mean on an 8x8 grid.
DHASH_SIZE = (9, 8)
AHASH_SIZE = (8, 8)

# Conservative match threshold: Hamming distance out of 64, per hash.
# Both hashes must be within it for two images to count as the same.
MAX_HASH_DISTANCE = 5

# Keeper preference among visual duplicates: camera-original formats
# beat delivery formats.
_FORMAT_RANK = {".heic": 2, ".heif": 2, ".dng": 2, ".tif": 2, ".tiff": 2}
_DEFAULT_FORMAT_RANK = 1


def sips_available():
    """True when the macOS `sips` decoder is usable."""
    return sys.platform == "darwin" and shutil.which("sips") is not None


def decode_gray(path, width, height):
    """Decode `path` to a `width` x `height` grayscale grid via sips.

    Returns a list of `height` rows, each a list of `width` ints in
    0-255, or None when decoding is unavailable or fails. This is the
    one function that shells out to sips for pixels; tests monkeypatch
    it (and `image_dimensions`) to simulate a Mac.
    """
    if not sips_available():
        return None
    fd, tmp = tempfile.mkstemp(suffix=".bmp")
    os.close(fd)
    try:
        result = subprocess.run(
            ["sips", "-s", "format", "bmp",
             "-z", str(height), str(width), path, "--out", tmp],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode != 0:
            return None
        with open(tmp, "rb") as fh:
            parsed = read_bmp_gray(fh.read())
    except OSError:
        return None
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    if parsed is None:
        return None
    src_w, src_h, rows = parsed
    if (src_w, src_h) != (width, height):
        rows = _resample(rows, src_w, src_h, width, height)
    return rows


def _resample(rows, src_w, src_h, width, height):
    """Nearest-neighbour resample of a grayscale grid."""
    return [[rows[min(src_h - 1, (y * src_h) // height)]
                 [min(src_w - 1, (x * src_w) // width)]
             for x in range(width)] for y in range(height)]


def read_bmp_gray(data):
    """Parse BMP bytes into (width, height, grayscale rows), or None.

    Minimal reader: uncompressed (BI_RGB) 24-bit and 32-bit BMPs with a
    BITMAPINFOHEADER or later, rows top-to-bottom. Anything else
    returns None -- an undecodable image is simply never matched.
    """
    try:
        if len(data) < 54 or data[0:2] != b"BM":
            return None
        offset = struct.unpack_from("<I", data, 10)[0]
        dib_size = struct.unpack_from("<I", data, 14)[0]
        if dib_size < 40:
            return None
        width = struct.unpack_from("<i", data, 18)[0]
        raw_height = struct.unpack_from("<i", data, 22)[0]
        planes, bpp = struct.unpack_from("<HH", data, 26)
        compression = struct.unpack_from("<I", data, 30)[0]
        if planes != 1 or bpp not in (24, 32) or compression != 0:
            return None
        if width <= 0 or raw_height == 0:
            return None
        top_down = raw_height < 0
        height = abs(raw_height)
        bytes_per_pixel = bpp // 8
        stride = ((bpp * width + 31) // 32) * 4
        rows = []
        for out_y in range(height):
            file_y = out_y if top_down else height - 1 - out_y
            base = offset + file_y * stride
            if base + width * bytes_per_pixel > len(data):
                return None
            row = []
            for x in range(width):
                pos = base + x * bytes_per_pixel
                blue, green, red = data[pos], data[pos + 1], data[pos + 2]
                row.append((red * 299 + green * 587 + blue * 114) // 1000)
            rows.append(row)
        return width, height, rows
    except (struct.error, IndexError):
        return None


def image_dimensions(path):
    """(width, height) of the original image via sips, or None."""
    if not sips_available():
        return None
    try:
        result = subprocess.run(
            ["sips", "-g", "pixelWidth", "-g", "pixelHeight", path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True)
    except OSError:
        return None
    if result.returncode != 0:
        return None
    width = height = None
    for line in result.stdout.splitlines():
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        try:
            if key == "pixelWidth":
                width = int(value)
            elif key == "pixelHeight":
                height = int(value)
        except ValueError:
            return None
    if width and height:
        return (width, height)
    return None


def dhash(rows):
    """64-bit gradient hash of a 9x8 grayscale grid."""
    bits = 0
    for row in rows:
        for x in range(len(row) - 1):
            bits = (bits << 1) | (1 if row[x] > row[x + 1] else 0)
    return bits


def ahash(rows):
    """64-bit average hash of an 8x8 grayscale grid."""
    flat = [px for row in rows for px in row]
    mean = sum(flat) / len(flat)
    bits = 0
    for px in flat:
        bits = (bits << 1) | (1 if px >= mean else 0)
    return bits


def fingerprint(path):
    """(dhash, ahash) for an image, or None when it cannot be decoded."""
    dgrid = decode_gray(path, *DHASH_SIZE)
    agrid = decode_gray(path, *AHASH_SIZE)
    if dgrid is None or agrid is None:
        return None
    return (dhash(dgrid), ahash(agrid))


def hamming(a, b):
    return bin(a ^ b).count("1")


def visually_same(fp_a, fp_b):
    """Conservative match: both hashes must be very close."""
    return (hamming(fp_a[0], fp_b[0]) <= MAX_HASH_DISTANCE
            and hamming(fp_a[1], fp_b[1]) <= MAX_HASH_DISTANCE)


def keeper_rank(path):
    """Sort key for choosing a group's keeper; bigger wins.

    Most pixels first (lost detail cannot be recovered), then
    camera-original formats, then the larger file.
    """
    dims = image_dimensions(path)
    pixels = dims[0] * dims[1] if dims else 0
    rank = _FORMAT_RANK.get(os.path.splitext(path)[1].lower(),
                            _DEFAULT_FORMAT_RANK)
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    return (pixels, rank, size)
