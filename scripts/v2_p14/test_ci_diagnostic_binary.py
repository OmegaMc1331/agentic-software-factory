"""Negative and positive cases for the private Linux Cargo staging boundary."""

import os
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ci_diagnostic_binary import Failure, StagingError, stage
from ci_privacy import MEMBER_LIMIT, PrivacyError, bounded_read, digest, encode
from run import MODES


@unittest.skipUnless(sys.platform == "linux", "The diagnostic stages native Linux builds")
class DiagnosticBinaryTests(unittest.TestCase):
    source = "1" * 40
    fingerprint = "2" * 64

    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.binary = self.root / "target/release/factory"
        self.binary.parent.mkdir(parents=True)
        self.destination = self.root / "stage"
        self.destination.mkdir(mode=0o700)
        self.receipt = self.root / "build-results.json"
        self.data = b"\x7fELF\x02\x01" + bytes(12) + b"\x3e\x00" + bytes(80)
        self.binary.write_bytes(self.data)
        self.binary.chmod(0o700)
        self.record = {
            "schemaVersion": 1, "testId": "build", "result": "PASS", "sourceUnchanged": True,
            "sourceCommit": self.source, "sourceFingerprint": self.fingerprint,
            "finalSourceFingerprint": self.fingerprint,
            "commands": [{"argv": MODES["build"][0], "exit": 0, "captureProblem": None}],
            "binary": {"path": str(self.binary), "profile": "release with LTO",
                       "bytes": len(self.data), "sha256": digest(self.data)},
        }
        self.write_receipt()

    def write_receipt(self):
        self.receipt.write_bytes(encode(self.record))

    def approved(self):
        return stage(self.root, self.receipt, self.source, self.fingerprint, self.destination)

    def rejected(self, category):
        with self.assertRaises(StagingError) as found:
            self.approved()
        self.assertEqual(found.exception.category, category)
        self.assertEqual(str(found.exception), "Diagnostic binary rejected")

    def test_regular_build_is_staged_with_independent_read_only_identity(self):
        result = self.approved()
        self.assertEqual(bounded_read(result.path), self.data)
        self.assertFalse(result.path.samefile(self.binary))
        self.assertEqual(stat.S_IMODE(result.path.stat().st_mode), 0o500)
        self.assertEqual(result.path.stat().st_nlink, 1)
        self.assertEqual(result.identity["sha256"], digest(self.data))

    def test_cargo_link_is_staged_without_relaxing_generic_reader(self):
        os.link(self.binary, self.binary.parent / "cargo-alias")
        with self.assertRaises(PrivacyError):
            bounded_read(self.binary)
        self.assertFalse(self.approved().path.samefile(self.binary))

    def test_wrong_build_digest(self):
        self.record["binary"]["sha256"] = "e" * 64
        self.write_receipt()
        self.rejected(Failure.DIGEST_MISMATCH)

    def test_source_change_between_open_and_read(self):
        original = os.fstat
        inode = self.binary.stat().st_ino
        changed = False

        def mutate(handle):
            nonlocal changed
            info = original(handle)
            if info.st_ino == inode and not changed:
                self.binary.write_bytes(self.data[:-1] + b"X")
                changed = True
            return info

        with patch("ci_diagnostic_binary.os.fstat", side_effect=mutate):
            self.rejected(Failure.SOURCE_CHANGED)

    def test_refuses_link_at_binary(self):
        self.binary.rename(self.root / "alternate")
        self.binary.symlink_to(self.root / "alternate")
        self.rejected(Failure.SOURCE_LOCATION)

    def test_refuses_link_at_parent(self):
        actual = self.root / "alternate"
        self.binary.parent.rename(actual)
        self.binary.parent.symlink_to(actual, target_is_directory=True)
        self.rejected(Failure.SOURCE_LOCATION)

    def test_unexpected_receipt_path(self):
        self.record["binary"]["path"] = str(self.root / "alternate")
        self.write_receipt()
        self.rejected(Failure.SOURCE_LOCATION)

    def test_fifo_is_refused_without_blocking(self):
        self.binary.unlink()
        os.mkfifo(self.binary, 0o700)
        self.rejected(Failure.SOURCE_TYPE)

    def test_oversized_receipt(self):
        self.record["binary"]["bytes"] = MEMBER_LIMIT + 1
        self.write_receipt()
        self.rejected(Failure.SOURCE_SIZE)

    def test_oversized_file_with_small_receipt(self):
        with self.binary.open("ab") as binary:
            binary.truncate(MEMBER_LIMIT + 1)
        self.rejected(Failure.SOURCE_SIZE)

    def test_existing_destination_with_any_link_type_is_refused(self):
        destination = self.destination / "factory"
        for kind in ("ordinary", "hard", "symbolic"):
            with self.subTest(kind=kind):
                if kind == "ordinary":
                    destination.write_bytes(b"fixture")
                elif kind == "hard":
                    os.link(self.binary, destination)
                else:
                    destination.symlink_to(self.binary)
                self.rejected(Failure.DESTINATION)
                destination.unlink()

    def test_wrong_source_identity(self):
        for change in ({"sourceCommit": "3" * 40}, {"finalSourceFingerprint": "4" * 64}):
            with self.subTest(change=change):
                prior = self.record.copy()
                self.record.update(change)
                self.write_receipt()
                self.rejected(Failure.SOURCE_IDENTITY)
                self.record = prior

    def test_incomplete_or_wrong_recipe_receipt(self):
        for change in ({"result": "FAIL"}, {"sourceUnchanged": False}, {"commands": []},
                       {"commands": [{"argv": MODES["build"][0], "exit": 1}]}):
            with self.subTest(change=change):
                prior = self.record.copy()
                self.record.update(change)
                self.write_receipt()
                self.rejected(Failure.BUILD_RECEIPT)
                self.record = prior
        self.receipt.write_bytes(b"not json")
        self.rejected(Failure.BUILD_RECEIPT)

    def test_wrong_machine_even_with_matching_digest(self):
        altered = b"x" * len(self.data)
        self.binary.write_bytes(altered)
        self.record["binary"]["sha256"] = digest(altered)
        self.write_receipt()
        self.rejected(Failure.EXECUTABLE)

    def test_non_executable_build_is_refused(self):
        self.binary.chmod(0o600)
        self.rejected(Failure.SOURCE_TYPE)

    def test_proven_bytes_still_require_full_privacy_screen(self):
        altered = self.data + b"\x00/home/" + b"synthetic-developer/sample.txt"
        self.binary.write_bytes(altered)
        self.record["binary"].update(bytes=len(altered), sha256=digest(altered))
        self.write_receipt()
        self.rejected(Failure.STAGED_PRIVACY)


if __name__ == "__main__":
    unittest.main()
