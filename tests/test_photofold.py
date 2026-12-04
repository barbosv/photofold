import os
import re
import struct
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from photofold import __version__, cli
from photofold import containers, core, dates, visual
from photofold.core import Runner, scan_exclude_for
from photofold.exif import jpeg_capture_date_from_bytes


def make_tiff(dt_text="2019:03:15 10:30:00"):
    """Build a TIFF block carrying one EXIF DateTimeOriginal."""
    date_bytes = dt_text.encode("ascii") + b"\x00"
    # TIFF: header(8) + IFD0(18) + ExifIFD(18) + date string
    exif_ifd_off = 8 + 18
    string_off = exif_ifd_off + 18
    tiff = bytearray()
    tiff += b"II" + struct.pack("<H", 42) + struct.pack("<I", 8)
    # IFD0: one entry, tag 0x8769 (ExifIFD pointer), LONG, 1, offset
    tiff += struct.pack("<H", 1)
    tiff += struct.pack("<HHI", 0x8769, 4, 1) + struct.pack("<I", exif_ifd_off)
    tiff += struct.pack("<I", 0)
    # Exif IFD: one entry, tag 0x9003, ASCII, len, offset to string
    tiff += struct.pack("<H", 1)
    tiff += struct.pack("<HHI", 0x9003, 2, len(date_bytes)) + struct.pack("<I", string_off)
    tiff += struct.pack("<I", 0)
    tiff += date_bytes
    return bytes(tiff)


def make_exif_jpeg(dt_text="2019:03:15 10:30:00", payload=b"image-bytes"):
    """Build minimal JPEG bytes carrying one EXIF DateTimeOriginal."""
    app1 = b"Exif\x00\x00" + make_tiff(dt_text)
    seg = b"\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1
    return b"\xff\xd8" + seg + payload + b"\xff\xd9"


_MAC_UNIX_OFFSET = 2082844800  # seconds from 1904-01-01 to 1970-01-01


def make_mp4(creation_unix=None, version=0):
    """Minimal MP4: ftyp + moov/mvhd with the given creation time.

    creation_unix is seconds since the Unix epoch (UTC); the mvhd box
    stores the value in the QuickTime epoch (1904). None writes zero.
    """
    created = (0 if creation_unix is None
               else int(creation_unix) + _MAC_UNIX_OFFSET)
    if version == 1:
        body = (b"\x01\x00\x00\x00" + struct.pack(">Q", created)
                + struct.pack(">Q", created) + struct.pack(">I", 1000)
                + struct.pack(">Q", 0))
    else:
        body = (b"\x00\x00\x00\x00" + struct.pack(">I", created)
                + struct.pack(">I", created) + struct.pack(">I", 1000)
                + struct.pack(">I", 0))
    mvhd = struct.pack(">I", 8 + len(body)) + b"mvhd" + body
    moov = struct.pack(">I", 8 + len(mvhd)) + b"moov" + mvhd
    ftyp = (struct.pack(">I", 24) + b"ftyp" + b"isom"
            + struct.pack(">I", 0) + b"isomiso2")
    return ftyp + moov


def make_heif(dt_text="2019:03:15 10:30:00"):
    """Minimal HEIF: ftyp + meta (iinf/iloc) + mdat holding an Exif item.

    The Exif item (item 1) is the 4-byte TIFF offset followed by a TIFF
    block, stored as the mdat payload; the iloc entry points at it with
    an absolute file offset.
    """
    exif_item = struct.pack(">I", 0) + make_tiff(dt_text)
    infe_body = (b"\x02\x00\x00\x00" + struct.pack(">HH", 1, 0)
                 + b"Exif" + b"Exif\x00")
    infe = struct.pack(">I", 8 + len(infe_body)) + b"infe" + infe_body
    iinf_body = b"\x00\x00\x00\x00" + struct.pack(">H", 1) + infe
    iinf = struct.pack(">I", 8 + len(iinf_body)) + b"iinf" + iinf_body

    def iloc(extent_offset):
        body = bytearray()
        body += b"\x00\x00\x00\x00"   # version 0 + flags
        body += bytes([0x44, 0x00])  # 4-byte offsets/lengths, no base
        body += struct.pack(">H", 1)  # item count
        body += struct.pack(">H", 1)  # item ID
        body += struct.pack(">H", 0)  # data reference index
        body += struct.pack(">H", 1)  # extent count
        body += struct.pack(">I", extent_offset)
        body += struct.pack(">I", len(exif_item))
        return struct.pack(">I", 8 + len(body)) + b"iloc" + bytes(body)

    ftyp_body = b"heic" + struct.pack(">I", 0) + b"mif1heic"
    ftyp = struct.pack(">I", 8 + len(ftyp_body)) + b"ftyp" + ftyp_body
    # The iloc box size does not depend on the offset value, so build
    # once with a placeholder to learn where the mdat payload lands.
    meta_body = b"\x00\x00\x00\x00" + iinf + iloc(0)
    meta = struct.pack(">I", 8 + len(meta_body)) + b"meta" + meta_body
    extent_offset = len(ftyp) + len(meta) + 8  # + the mdat box header
    meta_body = b"\x00\x00\x00\x00" + iinf + iloc(extent_offset)
    meta = struct.pack(">I", 8 + len(meta_body)) + b"meta" + meta_body
    mdat = struct.pack(">I", 8 + len(exif_item)) + b"mdat" + exif_item
    return ftyp + meta + mdat


def write(path, data, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    if mtime is not None:
        ts = mtime.timestamp()
        os.utime(path, (ts, ts))
    return path


class PhotofoldTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.src = os.path.join(self.tmp.name, "src")
        self.dst = os.path.join(self.tmp.name, "dst")
        self.trash = os.path.join(self.tmp.name, "trash")
        os.makedirs(self.src)
        os.makedirs(self.dst)
        self.collected = []

    def run_tool(self, source=None, dest=None, mode="move", dry_run=False,
                 visual=False):
        runner = Runner(source or self.src, dest or self.dst, mode=mode,
                        dry_run=dry_run, trash_dir=self.trash,
                        emit=self.collected.append, visual=visual)
        return runner.run(), runner


class TestExifParser(unittest.TestCase):
    def test_datetime_original(self):
        data = make_exif_jpeg("2019:03:15 10:30:00")
        self.assertEqual(jpeg_capture_date_from_bytes(data),
                         datetime(2019, 3, 15, 10, 30, 0))

    def test_garbage_returns_none(self):
        self.assertIsNone(jpeg_capture_date_from_bytes(b"not a jpeg at all"))
        self.assertIsNone(jpeg_capture_date_from_bytes(b""))
        self.assertIsNone(jpeg_capture_date_from_bytes(b"\xff\xd8\xff\xd9"))


class TestEmbeddedDates(PhotofoldTestCase):
    """HEIC EXIF and video mvhd dates (0.2.1): embedded beats name/mtime."""

    def test_video_mvhd_version0(self):
        unix = datetime(2021, 7, 4, 12, 0, 0,
                        tzinfo=timezone.utc).timestamp()
        path = write(os.path.join(self.src, "clip.mov"), make_mp4(unix),
                     mtime=datetime(2026, 12, 1, 12, 0))
        self.assertEqual(containers.video_capture_date(path),
                         datetime.fromtimestamp(unix))
        self.assertEqual(dates.capture_date(path),
                         datetime.fromtimestamp(unix))

    def test_video_mvhd_version1(self):
        unix = datetime(2019, 3, 15, 10, 30, 0,
                        tzinfo=timezone.utc).timestamp()
        path = write(os.path.join(self.src, "clip.mp4"),
                     make_mp4(unix, version=1),
                     mtime=datetime(2026, 12, 1, 12, 0))
        self.assertEqual(dates.capture_date(path),
                         datetime.fromtimestamp(unix))

    def test_video_is_filed_by_mvhd_not_mtime(self):
        unix = datetime(2019, 3, 15, 10, 30, 0,
                        tzinfo=timezone.utc).timestamp()
        write(os.path.join(self.src, "IMG_9999.mov"), make_mp4(unix),
              mtime=datetime(2026, 12, 1, 12, 0))  # export-stamped mtime
        stats, _ = self.run_tool()
        self.assertEqual((stats.moved, stats.errors), (1, 0))
        local = datetime.fromtimestamp(unix)
        self.assertTrue(os.path.exists(os.path.join(
            self.dst, str(local.year), core.MONTH_ABBR[local.month - 1],
            "IMG_9999.mov")))

    def test_video_zero_creation_falls_back_to_filename_date(self):
        path = write(os.path.join(self.src, "IMG_20210704_120000.mov"),
                     make_mp4(None), mtime=datetime(2020, 1, 1, 12, 0))
        self.assertIsNone(containers.video_capture_date(path))
        self.assertEqual(dates.capture_date(path), datetime(2021, 7, 4))

    def test_video_without_mvhd_falls_back_to_mtime(self):
        path = write(os.path.join(self.src, "clip.m4v"),
                     b"not a real video at all",
                     mtime=datetime(2018, 11, 2, 12, 0))
        self.assertIsNone(containers.video_capture_date(path))
        self.assertEqual(dates.capture_date(path),
                         datetime(2018, 11, 2, 12, 0))

    def test_heic_exif_date_beats_export_mtime(self):
        path = write(os.path.join(self.src, "IMG_0001.heic"), make_heif(),
                     mtime=datetime(2026, 12, 1, 12, 0))
        # sips is patched out: the pure-Python parse must produce it.
        with mock.patch.object(containers, "sips_creation_date",
                               return_value=None):
            self.assertEqual(containers.heic_capture_date(path),
                             datetime(2019, 3, 15, 10, 30, 0))
            self.assertEqual(dates.capture_date(path),
                             datetime(2019, 3, 15, 10, 30, 0))

    def test_heic_is_filed_by_exif_not_mtime(self):
        write(os.path.join(self.src, "IMG_0002.heic"), make_heif(),
              mtime=datetime(2026, 12, 1, 12, 0))
        with mock.patch.object(containers, "sips_creation_date",
                               return_value=None):
            stats, _ = self.run_tool()
        self.assertEqual((stats.moved, stats.errors), (1, 0))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "IMG_0002.heic")))

    def test_heic_unparseable_falls_back_to_sips(self):
        path = write(os.path.join(self.src, "IMG_0003.heic"), b"garbage",
                     mtime=datetime(2020, 1, 1, 12, 0))
        with mock.patch.object(containers, "sips_creation_date",
                               return_value=datetime(2017, 6, 1, 8, 0)):
            self.assertEqual(dates.capture_date(path),
                             datetime(2017, 6, 1, 8, 0))

    def test_heic_no_embedded_date_falls_back_to_filename_then_mtime(self):
        named = write(os.path.join(self.src, "IMG_20210704_120000.heic"),
                      b"garbage", mtime=datetime(2020, 1, 1, 12, 0))
        plain = write(os.path.join(self.src, "photo.heic"), b"garbage",
                      mtime=datetime(2018, 11, 2, 12, 0))
        with mock.patch.object(containers, "sips_creation_date",
                               return_value=None):
            self.assertEqual(dates.capture_date(named),
                             datetime(2021, 7, 4))
            self.assertEqual(dates.capture_date(plain),
                             datetime(2018, 11, 2, 12, 0))


class TestOrganize(PhotofoldTestCase):
    def test_exif_date_layout(self):
        write(os.path.join(self.src, "pic.jpg"), make_exif_jpeg())
        stats, _ = self.run_tool()
        self.assertEqual((stats.scanned, stats.moved, stats.errors), (1, 1, 0))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "pic.jpg")))
        self.assertFalse(os.path.exists(os.path.join(self.src, "pic.jpg")))

    def test_filename_date_beats_mtime(self):
        write(os.path.join(self.src, "IMG_20210704_120000.jpg"), b"plain",
              mtime=datetime(2020, 1, 1, 12, 0))
        stats, _ = self.run_tool()
        self.assertEqual(stats.moved, 1)
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2021", "Jul", "IMG_20210704_120000.jpg")))

    def test_mtime_fallback(self):
        write(os.path.join(self.src, "random.jpg"), b"plain",
              mtime=datetime(2018, 11, 2, 12, 0))
        stats, _ = self.run_tool()
        self.assertEqual(stats.moved, 1)
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2018", "Nov", "random.jpg")))

    def test_non_media_ignored(self):
        write(os.path.join(self.src, "notes.txt"), b"hello")
        write(os.path.join(self.src, "doc.pdf"), b"%PDF")
        stats, _ = self.run_tool()
        self.assertEqual(stats.scanned, 0)
        self.assertTrue(os.path.exists(os.path.join(self.src, "notes.txt")))


class TestDedupe(PhotofoldTestCase):
    def test_duplicate_different_name_trashed(self):
        blob = make_exif_jpeg(payload=b"same-content")
        keeper = write(os.path.join(self.src, "IMG_0001.jpg"), blob)
        dupe = write(os.path.join(self.src, "sub", "totally different name.jpg"), blob)
        stats, runner = self.run_tool()
        self.assertEqual((stats.trashed, stats.moved, stats.errors), (1, 1, 0))
        self.assertFalse(os.path.exists(dupe))
        self.assertTrue(os.path.exists(
            os.path.join(self.trash, "totally different name.jpg")))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "IMG_0001.jpg")))
        trash_lines = [l for l in runner.lines if l.startswith("TRASH ")]
        self.assertEqual(trash_lines,
                         ["TRASH {}  (duplicate of {})".format(dupe, keeper)])

    def test_copy_mode_duplicate_skipped_not_trashed(self):
        blob = make_exif_jpeg(payload=b"same-content")
        write(os.path.join(self.src, "a.jpg"), blob)
        dupe = write(os.path.join(self.src, "sub", "b.jpg"), blob)
        stats, _ = self.run_tool(mode="copy")
        self.assertEqual((stats.copied, stats.trashed, stats.skipped), (1, 0, 1))
        self.assertTrue(os.path.exists(dupe))  # left in place
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "a.jpg")))

    def test_collision_gets_suffix(self):
        write(os.path.join(self.src, "IMG_0001.jpg"),
              make_exif_jpeg(payload=b"first"))
        write(os.path.join(self.src, "sub", "IMG_0001.jpg"),
              make_exif_jpeg(payload=b"second"))
        stats, _ = self.run_tool()
        self.assertEqual(stats.moved, 2)
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "IMG_0001.jpg")))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "IMG_0001 (1).jpg")))


class TestInPlace(PhotofoldTestCase):
    def test_already_in_place_is_skipped(self):
        target = os.path.join(self.src, "2019", "Mar", "pic.jpg")
        write(target, make_exif_jpeg())
        stats, runner = self.run_tool(source=self.src, dest=self.src)
        self.assertEqual((stats.skipped, stats.moved, stats.trashed), (1, 0, 0))
        self.assertTrue(os.path.exists(target))
        self.assertEqual(runner.lines, [])

    def test_in_place_organizes_loose_file(self):
        write(os.path.join(self.src, "loose.jpg"), make_exif_jpeg())
        stats, _ = self.run_tool(source=self.src, dest=self.src)
        self.assertEqual(stats.moved, 1)
        self.assertTrue(os.path.exists(
            os.path.join(self.src, "2019", "Mar", "loose.jpg")))


class TestCliAndLog(PhotofoldTestCase):
    def test_end_to_end_log_format(self):
        write(os.path.join(self.src, "pic.jpg"), make_exif_jpeg())
        rc = cli.main([self.src, self.dst])
        self.assertEqual(rc, 0)
        logs = [n for n in os.listdir(self.dst)
                if re.fullmatch(r"photofold-\d{8}-\d{6}\.log", n)]
        self.assertEqual(len(logs), 1)
        with open(os.path.join(self.dst, logs[0]), encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        self.assertEqual(lines[0], "photofold " + __version__)
        self.assertRegex(lines[1], r"^started: \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")
        self.assertEqual(lines[2], "source: " + os.path.abspath(self.src))
        self.assertEqual(lines[3], "destination: " + os.path.abspath(self.dst))
        self.assertEqual(lines[4], "mode: move")
        self.assertEqual(lines[5], "")
        self.assertTrue(lines[6].startswith("MOVE "))
        self.assertTrue(lines[6].endswith(
            " -> " + os.path.join(os.path.abspath(self.dst), "2019", "Mar", "pic.jpg")))
        self.assertEqual(lines[7], "")
        self.assertEqual(lines[8],
                         "summary: scanned=1 moved=1 copied=0 trashed=0 "
                         "skipped=0 errors=0")

    def test_dry_run_changes_nothing_and_writes_no_log(self):
        path = write(os.path.join(self.src, "pic.jpg"), make_exif_jpeg())
        rc = cli.main([self.src, self.dst, "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(path))
        self.assertEqual(os.listdir(self.dst), [])

    def test_source_inside_destination_allowed(self):
        # e.g. an export folder TEMP on the target drive, filed into the
        # drive root: /Volumes/MY BOOK/TEMP -> /Volumes/MY BOOK
        temp = os.path.join(self.dst, "TEMP")
        write(os.path.join(temp, "pic.jpg"), make_exif_jpeg())
        stats, _ = self.run_tool(source=temp, dest=self.dst, mode="copy")
        self.assertEqual((stats.scanned, stats.copied, stats.errors), (1, 1, 0))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "pic.jpg")))
        self.assertIsNone(scan_exclude_for(temp, self.dst))

    def test_destination_inside_source_is_pruned_from_scan(self):
        inner = os.path.join(self.src, "filed")
        already = write(os.path.join(inner, "2019", "Mar", "old.jpg"),
                        make_exif_jpeg(payload=b"old"))
        write(os.path.join(self.src, "loose.jpg"), make_exif_jpeg())
        self.assertEqual(scan_exclude_for(self.src, inner), inner)
        stats, _ = self.run_tool(source=self.src, dest=inner)
        # Only the loose file is scanned; the destination tree is pruned,
        # so the already-filed photo is neither rescanned nor touched.
        self.assertEqual((stats.scanned, stats.moved, stats.errors), (1, 1, 0))
        self.assertTrue(os.path.exists(already))
        self.assertTrue(os.path.exists(
            os.path.join(inner, "2019", "Mar", "loose.jpg")))


class TestErrorLogging(PhotofoldTestCase):
    def test_hash_failure_logs_error_line_and_run_continues(self):
        bad = write(os.path.join(self.src, "bad.jpg"), b"junk")
        write(os.path.join(self.src, "good.jpg"), make_exif_jpeg())
        real_sha256_of = core.sha256_of

        def flaky(path, **kwargs):
            if path == bad:
                raise OSError("Permission denied")
            return real_sha256_of(path, **kwargs)

        with mock.patch.object(core, "sha256_of", flaky):
            stats, runner = self.run_tool()
        self.assertEqual((stats.scanned, stats.moved, stats.errors), (2, 1, 1))
        self.assertIn("ERROR {}: Permission denied".format(bad), runner.lines)
        self.assertTrue(os.path.exists(bad))  # failed file is left alone
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "good.jpg")))

    def test_move_failure_logs_error_line(self):
        path = write(os.path.join(self.src, "pic.jpg"), make_exif_jpeg())
        with mock.patch.object(core.shutil, "move",
                               side_effect=OSError("No space left on device")):
            stats, runner = self.run_tool()
        # Decided, so counted as moved, plus one error; no MOVE line.
        self.assertEqual((stats.moved, stats.errors), (1, 1))
        self.assertIn("ERROR {}: No space left on device".format(path),
                      runner.lines)
        self.assertFalse(any(l.startswith("MOVE ") for l in runner.lines))
        self.assertTrue(os.path.exists(path))

    def test_trash_failure_logs_error_line(self):
        blob = make_exif_jpeg(payload=b"same-content")
        write(os.path.join(self.src, "a.jpg"), blob)
        dupe = write(os.path.join(self.src, "sub", "b.jpg"), blob)
        with mock.patch.object(core, "trash_file",
                               side_effect=OSError("Trash unavailable")):
            stats, runner = self.run_tool()
        self.assertEqual((stats.trashed, stats.moved, stats.errors), (1, 1, 1))
        self.assertIn("ERROR {}: Trash unavailable".format(dupe), runner.lines)
        self.assertFalse(any(l.startswith("TRASH ") for l in runner.lines))
        self.assertTrue(os.path.exists(dupe))  # never hard-deleted


class TestPhotosLibrary(PhotofoldTestCase):
    def test_photoslibrary_is_never_scanned(self):
        library = os.path.join(self.src, "My Photos.PHOTOSLIBRARY")
        inside = write(os.path.join(library, "originals", "hidden.jpg"),
                       make_exif_jpeg(payload=b"library"))
        write(os.path.join(self.src, "loose.jpg"), make_exif_jpeg())
        stats, _ = self.run_tool()
        self.assertEqual((stats.scanned, stats.moved, stats.errors), (1, 1, 0))
        self.assertTrue(os.path.exists(inside))  # untouched
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "loose.jpg")))


class TestLivePhotoPairs(PhotofoldTestCase):
    def test_pair_is_filed_on_the_images_date(self):
        write(os.path.join(self.src, "IMG_1234.heic"), b"heic-bytes",
              mtime=datetime(2021, 7, 4, 12, 0))
        write(os.path.join(self.src, "IMG_1234.mov"), b"mov-bytes",
              mtime=datetime(2019, 1, 15, 12, 0))  # would file 2019/Jan alone
        stats, _ = self.run_tool()
        self.assertEqual((stats.moved, stats.errors), (2, 0))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2021", "Jul", "IMG_1234.heic")))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2021", "Jul", "IMG_1234.mov")))

    def test_pair_shares_a_collision_suffix(self):
        # Different content already filed under the image's name.
        write(os.path.join(self.dst, "2021", "Jul", "IMG_1234.heic"),
              b"other-bytes")
        write(os.path.join(self.src, "IMG_1234.heic"), b"heic-bytes",
              mtime=datetime(2021, 7, 4, 12, 0))
        write(os.path.join(self.src, "IMG_1234.mov"), b"mov-bytes",
              mtime=datetime(2021, 7, 4, 12, 0))
        stats, _ = self.run_tool()
        self.assertEqual((stats.moved, stats.errors), (2, 0))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2021", "Jul", "IMG_1234 (1).heic")))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2021", "Jul", "IMG_1234 (1).mov")))

    def test_duplicate_pair_member_trashed_twin_still_pairs(self):
        blob = b"heic-bytes"
        write(os.path.join(self.src, "IMG_1234.heic"), blob,
              mtime=datetime(2021, 7, 4, 12, 0))
        dupe = write(os.path.join(self.src, "sub", "IMG_1234.heic"), blob,
                     mtime=datetime(2021, 7, 4, 12, 0))
        write(os.path.join(self.src, "IMG_1234.mov"), b"mov-bytes",
              mtime=datetime(2019, 1, 15, 12, 0))
        stats, _ = self.run_tool()
        self.assertEqual((stats.trashed, stats.moved, stats.errors), (1, 2, 0))
        self.assertFalse(os.path.exists(dupe))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2021", "Jul", "IMG_1234.heic")))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2021", "Jul", "IMG_1234.mov")))


class TestAaeSidecars(PhotofoldTestCase):
    def test_identical_aae_files_are_never_duplicates(self):
        empty_edit = b"empty adjustment data"
        write(os.path.join(self.src, "IMG_0001.jpg"),
              make_exif_jpeg(payload=b"photo-one"))
        write(os.path.join(self.src, "IMG_0001.aae"), empty_edit)
        write(os.path.join(self.src, "IMG_0002.jpg"),
              make_exif_jpeg("2020:06:20 09:00:00", payload=b"photo-two"))
        write(os.path.join(self.src, "IMG_0002.aae"), empty_edit)
        stats, _ = self.run_tool()
        # The two .aae files are byte-identical but belong to different
        # photos: neither is trashed, and each lands in its own photo's
        # month folder.
        self.assertEqual((stats.trashed, stats.moved, stats.errors), (0, 4, 0))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "IMG_0001.aae")))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2020", "Jun", "IMG_0002.aae")))

    def test_aae_follows_heic_embedded_date(self):
        write(os.path.join(self.src, "IMG_0007.heic"), make_heif(),
              mtime=datetime(2026, 12, 1, 12, 0))
        write(os.path.join(self.src, "IMG_0007.aae"), b"adjustments",
              mtime=datetime(2026, 12, 1, 12, 0))
        with mock.patch.object(containers, "sips_creation_date",
                               return_value=None):
            stats, _ = self.run_tool()
        self.assertEqual((stats.trashed, stats.moved, stats.errors), (0, 2, 0))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "IMG_0007.heic")))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "IMG_0007.aae")))

    def test_aae_matches_photo_with_iphoto_original_stem(self):
        write(os.path.join(self.src, "IMG_9732.jpg"), make_exif_jpeg())
        write(os.path.join(self.src, "IMG_O9732.aae"), b"adjustments")
        stats, _ = self.run_tool()
        self.assertEqual((stats.trashed, stats.moved, stats.errors), (0, 2, 0))
        # The sidecar keeps its own name in its photo's month folder.
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "IMG_O9732.aae")))

    def test_orphan_aae_files_by_mtime_and_is_never_a_duplicate(self):
        blob = b"empty adjustment data"
        # Identical content already filed in the would-be month folder
        # must not make the orphan a duplicate.
        write(os.path.join(self.dst, "2018", "Nov", "OTHER.aae"), blob)
        write(os.path.join(self.src, "IMG_5555.aae"), blob,
              mtime=datetime(2018, 11, 2, 12, 0))
        stats, _ = self.run_tool()
        self.assertEqual((stats.trashed, stats.moved, stats.errors), (0, 1, 0))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2018", "Nov", "IMG_5555.aae")))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2018", "Nov", "OTHER.aae")))

    def test_aae_of_a_duplicate_photo_organizes_on_its_own(self):
        blob = make_exif_jpeg(payload=b"same-photo")
        write(os.path.join(self.src, "IMG_2000.jpg"), blob)
        write(os.path.join(self.src, "sub", "IMG_2000.jpg"), blob)
        write(os.path.join(self.src, "sub", "IMG_2000.aae"), b"adjustments",
              mtime=datetime(2020, 5, 5, 12, 0))
        stats, _ = self.run_tool()
        # The sub/ photo is trashed as a duplicate of the keeper; its
        # sidecar is not. With no keeper photo in its own folder, the
        # sidecar files solo, by its own mtime.
        self.assertEqual((stats.trashed, stats.moved, stats.errors), (1, 2, 0))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "IMG_2000.jpg")))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2020", "May", "IMG_2000.aae")))


class TestAppleDouble(PhotofoldTestCase):
    def test_appledouble_sidecars_are_never_scanned(self):
        sidecar = write(os.path.join(self.src, "._IMG_1.jpg"),
                        make_exif_jpeg(payload=b"sidecar"))
        write(os.path.join(self.src, "IMG_1.jpg"), make_exif_jpeg())
        stats, _ = self.run_tool()
        # The sidecar is not counted as scanned and produces no error,
        # even though its extension matches a media type.
        self.assertEqual((stats.scanned, stats.moved, stats.errors), (1, 1, 0))
        self.assertTrue(os.path.exists(sidecar))  # left exactly as found
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "IMG_1.jpg")))


class TestDestinationDedupe(PhotofoldTestCase):
    def test_later_run_duplicate_under_a_different_name(self):
        blob = b"video-bytes" * 100
        when = datetime(2026, 9, 8, 3, 12)
        write(os.path.join(self.src, "IMG_2897.m4v"), blob, mtime=when)
        stats, _ = self.run_tool()
        self.assertEqual((stats.moved, stats.trashed, stats.errors), (1, 0, 0))
        filed = os.path.join(self.dst, "2026", "Sep", "IMG_2897.m4v")
        self.assertTrue(os.path.exists(filed))

        # A later run: the same photo arrives again, under a new name.
        src2 = os.path.join(self.tmp.name, "src2")
        dupe = write(os.path.join(src2, "IMG_2897 (1).m4v"), blob, mtime=when)
        stats, runner = self.run_tool(source=src2)
        self.assertEqual((stats.scanned, stats.moved, stats.trashed,
                          stats.errors), (1, 0, 1, 0))
        self.assertFalse(os.path.exists(dupe))
        self.assertTrue(os.path.exists(
            os.path.join(self.trash, "IMG_2897 (1).m4v")))
        # Still exactly one copy at the destination.
        self.assertEqual(os.listdir(os.path.join(self.dst, "2026", "Sep")),
                         ["IMG_2897.m4v"])
        trash_lines = [l for l in runner.lines if l.startswith("TRASH ")]
        self.assertEqual(trash_lines,
                         ["TRASH {}  (duplicate of {})".format(dupe, filed)])

    def test_same_size_different_content_is_not_a_duplicate(self):
        filed = write(os.path.join(self.dst, "2019", "Mar", "pic.jpg"),
                      make_exif_jpeg(payload=b"A" * 50))
        write(os.path.join(self.src, "pic.jpg"),
              make_exif_jpeg(payload=b"B" * 50))  # same size, other bytes
        stats, _ = self.run_tool()
        self.assertEqual((stats.moved, stats.trashed, stats.errors), (1, 0, 0))
        with open(filed, "rb") as fh:
            self.assertEqual(fh.read(), make_exif_jpeg(payload=b"A" * 50))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "pic (1).jpg")))


def make_bmp(width, height, pixel_fn):
    """Build uncompressed 24-bit BMP bytes.

    pixel_fn(x, y) -> gray value 0-255, with y measured from the top.
    """
    stride = ((width * 3 + 3) // 4) * 4
    pixels = bytearray()
    for y in range(height - 1, -1, -1):  # BMP rows are bottom-up
        row = bytearray()
        for x in range(width):
            v = pixel_fn(x, y)
            row += bytes((v, v, v))  # BMP stores B, G, R
        row += b"\x00" * (stride - width * 3)
        pixels += row
    header_size = 14 + 40
    data = bytearray()
    data += b"BM" + struct.pack("<IHHI", header_size + len(pixels),
                                0, 0, header_size)
    data += struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0,
                        len(pixels), 2835, 2835, 0, 0)
    data += pixels
    return bytes(data)


def gradient_pattern(width, height):
    """A smooth gradient defined in normalized coordinates, so the same
    function sampled at any resolution describes the same 'photo'."""
    def fn(x, y):
        nx = x / (width - 1) if width > 1 else 0
        ny = y / (height - 1) if height > 1 else 0
        return min(255, int(200 * nx) + int(55 * ny))
    return fn


def inverted_pattern(width, height):
    base = gradient_pattern(width, height)
    return lambda x, y: 255 - base(x, y)


def fake_decode_gray(path, width, height):
    """Simulates sips decoding: parses the file with photofold's own BMP
    reader and resamples to the requested grid."""
    with open(path, "rb") as fh:
        parsed = visual.read_bmp_gray(fh.read())
    if parsed is None:
        return None
    src_w, src_h, rows = parsed
    return visual._resample(rows, src_w, src_h, width, height)


def fake_image_dimensions(path):
    with open(path, "rb") as fh:
        parsed = visual.read_bmp_gray(fh.read())
    if parsed is None:
        return None
    return (parsed[0], parsed[1])


def fake_sips():
    """Context manager making the visual module believe sips exists."""
    return mock.patch.multiple(
        visual,
        sips_available=lambda: True,
        decode_gray=fake_decode_gray,
        image_dimensions=fake_image_dimensions)


class TestVisualDedupe(PhotofoldTestCase):
    def _write_images(self):
        mtime = datetime(2020, 5, 5, 12, 0)
        small = write(os.path.join(self.src, "small.bmp"),
                      make_bmp(32, 32, gradient_pattern(32, 32)),
                      mtime=mtime)
        big = write(os.path.join(self.src, "sub", "big.bmp"),
                    make_bmp(64, 64, gradient_pattern(64, 64)),
                    mtime=mtime)
        other = write(os.path.join(self.src, "other.bmp"),
                      make_bmp(32, 32, inverted_pattern(32, 32)),
                      mtime=mtime)
        return small, big, other

    def test_visual_grouping_keeps_higher_resolution(self):
        small, big, other = self._write_images()
        with fake_sips():
            stats, runner = self.run_tool(visual=True)
        self.assertEqual((stats.scanned, stats.trashed, stats.moved,
                          stats.errors), (3, 1, 2, 0))
        trash_lines = [l for l in runner.lines if l.startswith("TRASH ")]
        self.assertEqual(trash_lines, [
            "TRASH {}  (visual duplicate of {})".format(small, big)])
        self.assertTrue(os.path.exists(os.path.join(self.trash, "small.bmp")))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2020", "May", "big.bmp")))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2020", "May", "other.bmp")))

    def test_visual_off_by_default(self):
        self._write_images()
        stats, _ = self.run_tool()
        self.assertEqual((stats.trashed, stats.moved), (0, 3))

    def test_visual_without_sips_warns_and_continues(self):
        write(os.path.join(self.src, "pic.bmp"),
              make_bmp(16, 16, gradient_pattern(16, 16)),
              mtime=datetime(2020, 5, 5, 12, 0))
        with mock.patch.object(visual, "sips_available", lambda: False):
            stats, _ = self.run_tool(visual=True)
        self.assertEqual((stats.moved, stats.trashed, stats.errors), (1, 0, 0))
        self.assertTrue(any("sips" in line for line in self.collected))


class TestMultipleSources(PhotofoldTestCase):
    def setUp(self):
        super().setUp()
        self.src2 = os.path.join(self.tmp.name, "src2")
        os.makedirs(self.src2)

    def test_dedupe_across_sources(self):
        blob = make_exif_jpeg(payload=b"shared-content")
        write(os.path.join(self.src, "a.jpg"), blob)
        write(os.path.join(self.src2, "b.jpg"), blob)  # dupe, other source
        write(os.path.join(self.src2, "c.jpg"),
              make_exif_jpeg(payload=b"unique"))
        runner = Runner([self.src, self.src2], self.dst,
                        trash_dir=self.trash, emit=self.collected.append)
        stats = runner.run()
        self.assertEqual((stats.scanned, stats.trashed, stats.moved),
                         (3, 1, 2))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "a.jpg")))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "c.jpg")))

    def test_cli_positional_sources_then_destination(self):
        write(os.path.join(self.src, "a.jpg"), make_exif_jpeg())
        write(os.path.join(self.src2, "b.jpg"),
              make_exif_jpeg(payload=b"second"))
        rc = cli.main([self.src, self.src2, self.dst])
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "a.jpg")))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "b.jpg")))

    def test_cli_output_flag_makes_all_positionals_sources(self):
        write(os.path.join(self.src, "a.jpg"), make_exif_jpeg())
        write(os.path.join(self.src2, "b.jpg"),
              make_exif_jpeg(payload=b"second"))
        rc = cli.main([self.src, self.src2, "-o", self.dst])
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "a.jpg")))
        self.assertTrue(os.path.exists(
            os.path.join(self.dst, "2019", "Mar", "b.jpg")))


if __name__ == "__main__":
    unittest.main()
