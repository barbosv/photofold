import os
import re
import struct
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from photofold import __version__, cli
from photofold import core
from photofold.core import Runner, scan_exclude_for
from photofold.exif import jpeg_capture_date_from_bytes


def make_exif_jpeg(dt_text="2019:03:15 10:30:00", payload=b"image-bytes"):
    """Build minimal JPEG bytes carrying one EXIF DateTimeOriginal."""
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
    app1 = b"Exif\x00\x00" + bytes(tiff)
    seg = b"\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1
    return b"\xff\xd8" + seg + payload + b"\xff\xd9"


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

    def run_tool(self, source=None, dest=None, mode="move", dry_run=False):
        runner = Runner(source or self.src, dest or self.dst, mode=mode,
                        dry_run=dry_run, trash_dir=self.trash,
                        emit=self.collected.append)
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


if __name__ == "__main__":
    unittest.main()
