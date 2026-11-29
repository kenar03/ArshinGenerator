from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from arshin_generator.readers import read_protocol, rtd
from arshin_generator.source_files import CHANGED, StaleSources, observe, check_content
from tests.test_workflow import fixture


class SourceSnapshotTests(unittest.TestCase):
    def test_successful_read_records_exact_snapshot_and_detects_atomic_replacement(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            protocol = fixture(root / "original.xlsx", "Исходный", "001B6")
            self.assertEqual(protocol.path, root / "original.xlsx")
            self.assertEqual(protocol.digest, sha256(protocol.path.read_bytes()).hexdigest())
            self.assertEqual(protocol.source_stamp, observe(protocol.path))
            self.assertEqual(check_content([protocol]), {protocol.path: protocol.source_stamp})
            temporary = root / "replacement.xlsx"
            temporary.write_bytes(protocol.path.read_bytes())
            original_stat = protocol.path.stat()
            os.utime(temporary, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
            temporary.replace(protocol.path)
            self.assertNotEqual(protocol.source_stamp, observe(protocol.path))
            with self.assertRaises(StaleSources) as caught:
                check_content([protocol])
            self.assertEqual(caught.exception.issues, {protocol.path: CHANGED})

    def test_equal_metadata_does_not_bypass_sha256(self):
        with TemporaryDirectory() as directory:
            protocol = fixture(Path(directory) / "original.xlsx", "Исходный", "001B6")
            metadata = protocol.path.stat()
            with protocol.path.open("r+b") as stream:
                stream.seek(-1, os.SEEK_END)
                stream.write(b"\x01")
            os.utime(protocol.path, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
            observed = observe(protocol.path)
            self.assertEqual(observed.size, protocol.source_stamp.size)
            self.assertEqual(observed.modified_ns, protocol.source_stamp.modified_ns)
            # Force the same reported metadata on filesystems that do update ctime on an in-place write.
            with self.assertRaises(StaleSources) as caught:
                check_content([replace(protocol, source_stamp=observed)])
            self.assertEqual(caught.exception.issues, {protocol.path: CHANGED})

    def test_excel_replacement_during_parsing_discards_the_snapshot(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            original = fixture(root / "original.xlsx", "Исходный", "001B6")
            replacement = fixture(root / "replacement.xlsx", "Исправленный", "002B6")
            parse = rtd.read

            def replacing(book, protocol):
                parse(book, protocol)
                replacement.path.replace(original.path)

            with patch.object(rtd, "read", side_effect=replacing):
                discarded = read_protocol(original.path)
            self.assertEqual(discarded.source_problem, CHANGED)
            self.assertIsNone(discarded.source_stamp)
            self.assertFalse(discarded.instruments or discarded.fields or discarded.digest)
            self.assertEqual(read_protocol(original.path).digest, replacement.digest)
