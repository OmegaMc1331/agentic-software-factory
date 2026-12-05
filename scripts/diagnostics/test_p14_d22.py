"""Disposable POSIX contracts for the observation path. No Rust candidate executes."""

from contextlib import contextmanager, nullcontext
import importlib.util
import json
import os
from pathlib import Path
import stat
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parent))
import p14_d22 as driver
from p14_d22_policy import NoFollowFilesystem, Observer


THIN = b"\xcf\xfa\xed\xfe" + struct.pack("<I", 0x01000007) + bytes(24)
ARM = b"\xcf\xfa\xed\xfe" + struct.pack("<I", 0x0100000C) + bytes(24)


@unittest.skipUnless(os.name == "posix", "requires actual descriptor-relative POSIX operations")
class ProvenanceContracts(unittest.TestCase):
    def setUp(self):
        self.addCleanup((folder := tempfile.TemporaryDirectory()).cleanup)
        self.owned = Path(folder.name).resolve()
        self.home = self.owned / "home"
        self.brew = self.owned / "prefix"
        self.home.mkdir()
        self.brew.mkdir()
        self.keg = self.brew / "Cellar/rustup/1.29.0"
        self.home_exe = self.home / ".cargo/bin/rustup"
        self.opt = self.brew / "opt/rustup"
        self.bin = self.brew / "bin/rustup"
        self.fs = NoFollowFilesystem()
        self.observer = Observer(self.fs, self.home, self.brew, os.geteuid())

    def content(self, path, body=THIN):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        path.chmod(0o700)
        return path

    def link(self, path, target):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target)

    def outcome(self, candidate, predicate, code):
        found = self.observer.observe()[0][candidate]
        self.assertEqual((found["firstRejectingPredicate"], found["d21Eligibility"]), (predicate, code))
        return found

    def install_wrapper(self):
        self.content(self.keg / "bin/rustup", b"#!/bin/sh\nexit 120\n")
        actual = self.content(self.keg / "libexec/bin/rustup-init")
        self.link(self.keg / "libexec/bin/rustup", "rustup-init")
        self.link(self.opt, self.keg)
        return actual

    def test_exact_d21_home_rejection_and_absent_brew_fallback(self):
        outside = self.content(self.owned / "outside" / "rustup", b"unapproved")
        self.link(self.home_exe, outside)
        rows, order, _ = self.observer.observe()
        legacy = os.environ.get("D22_LEGACY_POLICY")
        self.assertTrue(legacy, "Run this contract with the exact archived D21 source")
        loader = importlib.util.spec_from_file_location("d21_original", legacy)
        module = importlib.util.module_from_spec(loader)
        sys.modules[loader.name] = module
        loader.loader.exec_module(module)
        with self.assertRaises(module.RustupError) as old:
            module.discover(self.home, self.brew)
        self.assertEqual((order["classification"], order["homeState"]), (old.exception.code, old.exception.home_state))
        self.assertEqual(order["classification"], "RUSTUP_PREFIX_REJECTED")
        self.assertEqual(rows["HOME"]["firstRejectingPredicate"], "LINK_DESTINATION_OUTSIDE_SCOPE")
        self.assertEqual(order["considered"], ["HOME", "BREW_OPT", "BREW_BIN"])

    def test_all_candidates_examined_even_when_home_matches_and_brew_rejects(self):
        self.content(self.home_exe)
        self.link(self.opt, self.owned / "outside")
        self.link(self.bin, self.content(self.keg / "bin/rustup"))
        with patch.object(self.observer, "probe", wraps=self.observer.probe) as calls:
            rows, order, _ = self.observer.observe()
        self.assertEqual([call.args[0] for call in calls.call_args_list], ["HOME", "BREW_OPT", "BREW_BIN"])
        self.assertEqual(order["considered"], ["HOME"])
        self.assertEqual(order["selected"], "HOME")
        self.assertEqual(rows["BREW_OPT"]["firstRejectingPredicate"], "LINK_DESTINATION_OUTSIDE_SCOPE")
        self.assertEqual(rows["BREW_BIN"]["d21Eligibility"], "ELIGIBLE_BY_FILE_POLICY")

    def test_nonmissing_brew_rejection_short_circuits_like_d21(self):
        self.link(self.opt, self.owned / "outside")
        self.link(self.bin, self.content(self.keg / "bin/rustup"))
        rows, order, _ = self.observer.observe()
        self.assertEqual(rows["BREW_BIN"]["d21Eligibility"], "ELIGIBLE_BY_FILE_POLICY")
        self.assertEqual(order["considered"], ["HOME", "BREW_OPT"])
        self.assertIsNone(order["selected"])

    def test_missing_and_broken_link_are_distinct(self):
        self.outcome("HOME", "ENTRY_OR_REQUIRED_MEMBER_MISSING", "MISSING")
        self.link(self.home_exe, self.home / "missing")
        self.outcome("HOME", "LINK_MEMBER_MISSING", "RUSTUP_BROKEN_LINK")

    def test_noncanonical_trust_root_rejected_without_target_lookup(self):
        self.home.rmdir()
        other = self.owned / "other"
        other.mkdir()
        self.link(self.home, other)
        with patch.object(self.fs, "readlink", side_effect=AssertionError("rejected root was followed")):
            report = self.outcome("HOME", "NONCANONICAL_TRUST_ROOT", "RUSTUP_PREFIX_REJECTED")
        self.assertFalse(report["rootCanonical"])
        self.assertTrue(report["unsafeRootTargetUninspected"])

    def test_escaping_link_uses_no_outside_syscall(self):
        secret = self.content(self.owned / "outside" / "private", THIN)
        self.link(self.home_exe, secret)
        with patch.object(self.fs, "lstat", wraps=self.fs.lstat) as calls:
            self.outcome("HOME", "LINK_DESTINATION_OUTSIDE_SCOPE", "RUSTUP_PREFIX_REJECTED")
        self.assertFalse(any(call.args[0].is_relative_to(secret.parent) for call in calls.call_args_list))

    def test_post_swap_parent_cannot_escape_descriptor_boundary(self):
        child = self.home / "child"
        other = self.owned / "outside"
        member = self.content(other / "member")
        self.link(child, other)
        with self.assertRaisesRegex(ValueError, "NONCANONICAL_ANCESTOR"):
            self.fs.lstat(child / member.name)

    def test_unexpected_cellar_structure_and_version_are_distinct(self):
        self.link(self.bin, self.content(self.brew / "Cellar/other/1.29.0/bin/rustup"))
        self.outcome("BREW_BIN", "UNEXPECTED_CELLAR_STRUCTURE", "RUSTUP_PREFIX_REJECTED")
        self.bin.unlink()
        self.link(self.bin, self.content(self.keg.parent / "invalid" / "bin/rustup"))
        self.outcome("BREW_BIN", "UNEXPECTED_KEG_VERSION", "RUSTUP_PREFIX_REJECTED")

    def test_original_wrapper_same_keg_alias_and_formula_metadata(self):
        self.install_wrapper()
        self.content(self.keg / "INSTALL_RECEIPT.json", b'{"source":{"tap":"homebrew/core"},"poured_from_bottle":true}')
        rows, order, formula = self.observer.observe()
        detail = rows["BREW_OPT"]
        self.assertEqual(order["selected"], "BREW_OPT")
        self.assertEqual(detail["selectionOrigin"], "HOMEBREW_WRAPPED")
        self.assertTrue(detail["sameKegAlias"] and detail["identityStable"] and detail["recheckStable"])
        self.assertEqual(formula["BREW_OPT"], {"receipt": "OBSERVED", "tap": "HOMEBREW_CORE",
                                               "pouredFromBottle": True, "versionedCellar": True})

    def test_cross_keg_wrapper_rejected(self):
        self.install_wrapper()
        alias = self.keg / "libexec/bin/rustup"
        alias.unlink()
        elsewhere = self.content(self.keg.parent / "1.29.1/libexec/bin/rustup")
        self.link(alias, elsewhere)
        self.outcome("BREW_OPT", "WRAPPER_TARGET_OUTSIDE_EXPECTED_KEG", "RUSTUP_PREFIX_REJECTED")

    def test_ownership_rejection_remains_distinct(self):
        self.content(self.home_exe)
        actual = self.fs.lstat

        def fake(path):
            original = actual(path)
            if path != self.home_exe:
                return original
            values = list(original)
            values[4] = max(1337, os.geteuid() + 1)
            return os.stat_result(values)

        with patch.object(self.fs, "lstat", side_effect=fake):
            self.outcome("HOME", "OWNER_OUTSIDE_TRUST_SET", "RUSTUP_OWNERSHIP_REJECTED")

    def test_world_and_group_writability_rejections(self):
        self.content(self.home_exe).chmod(0o702)
        self.outcome("HOME", "WORLD_WRITABLE", "RUSTUP_WRITABLE_BOUNDARY")
        self.home_exe.chmod(0o720)
        with patch("p14_d22_policy.trusted_group", return_value=False):
            self.outcome("HOME", "GROUP_WRITABLE_WITHOUT_TRUST", "RUSTUP_WRITABLE_BOUNDARY")

    def test_format_and_native_architecture_rejection(self):
        self.content(self.home_exe, b"not-mach-o")
        self.outcome("HOME", "MACH_O_MAGIC", "RUSTUP_FORMAT_REJECTED")
        self.content(self.home_exe, ARM)
        self.outcome("HOME", "THIN_NOT_X86_64", "RUSTUP_ARCHITECTURE_REJECTED")
        self.content(self.home_exe).chmod(0o600)
        self.outcome("HOME", "EXECUTABLE_BIT_MISSING", "RUSTUP_FORMAT_REJECTED")

    def test_digest_identity_change_detected(self):
        self.content(self.home_exe)
        read = self.fs.read_regular

        @contextmanager
        def swapped(path, info):
            with read(path, info) as stream:
                path.write_bytes(THIN + b"\0")
                yield stream

        with patch.object(self.fs, "read_regular", side_effect=swapped):
            self.outcome("HOME", "EXECUTABLE_CHANGED_DURING_HASH", "RUSTUP_IDENTITY_CHANGED")

    def test_inaccessible_entry_and_all_later_probes(self):
        read = self.fs.lstat

        def access(path):
            if path == self.home:
                raise PermissionError("private path deliberately not published")
            return read(path)

        self.link(self.bin, self.content(self.keg / "bin/rustup"))
        with patch.object(self.fs, "lstat", side_effect=access):
            rows, order, _ = self.observer.observe()
        self.assertEqual(rows["HOME"]["firstRejectingPredicate"], "ENTRY_INACCESSIBLE")
        self.assertEqual(order["homeState"], "HOME_STAT_REJECTED")
        self.assertEqual(order["selected"], "BREW_BIN")

    def test_complete_receipts_keep_rejection_separate_from_observation_success(self):
        self.link(self.home_exe, self.owned / "private-filename")
        rows = []
        with patch("subprocess.Popen", side_effect=AssertionError("candidate executed")), \
                patch("os.execve", side_effect=AssertionError("candidate executed")):
            result = driver.campaign(lambda: {"verified": True}, lambda: {"verified": True},
                                     lambda: self.observer, clock=lambda _: nullcontext(), publish=rows.append)
        self.assertEqual(result, 0)
        self.assertEqual(tuple(row["step"] for row in rows[:-1]), driver.RECEIPTS)
        self.assertEqual(rows[-1]["counts"], {"PASS": 7, "FAIL": 0, "BLOCKED": 0})
        self.assertEqual(rows[5]["evidence"]["classification"], "RUSTUP_PREFIX_REJECTED")
        serialized = json.dumps(rows)
        self.assertNotIn(str(self.owned), serialized)
        self.assertNotIn("private-filename", serialized)
        self.assertEqual(rows[-1]["rustupInvocation"], "NOT_RUN")

    def test_timeout_keeps_remaining_observations_independent(self):
        rows = []
        original = self.observer.probe

        def with_deadline(name, candidate):
            if name == "HOME":
                raise driver.ObservationDeadline
            return original(name, candidate)

        with patch.object(self.observer, "probe", side_effect=with_deadline):
            result = driver.campaign(lambda: {"verified": True}, lambda: {"verified": True},
                                     lambda: self.observer, clock=lambda _: nullcontext(), publish=rows.append)
        self.assertEqual(result, 1)
        self.assertEqual(rows[-1]["counts"], {"PASS": 5, "FAIL": 1, "BLOCKED": 1})
        self.assertEqual(rows[2]["classification"], "OBSERVATION_TIMEOUT")
        self.assertEqual(rows[5]["evidence"], {"prerequisites": ["HOME"]})


class ScopeContracts(unittest.TestCase):
    def test_branch_creation_scope_and_budgets(self):
        workflow = (driver.ROOT / ".github/workflows/p14-d22.yml").read_text(encoding="utf-8")
        self.assertIn("branches: [codex/v2-p14-d22-diagnostics]", workflow)
        self.assertIn("runs-on: macos-15-intel", workflow)
        self.assertIn("timeout-minutes: 5", workflow)
        self.assertIn("github.event.created && github.run_attempt == 1", workflow)
        self.assertIn("persist-credentials: false", workflow)
        self.assertNotRegex(workflow, r"cargo|rustup toolchain|actions/cache|upload-artifact|workflow_dispatch|pull_request")
        self.assertLess(sum(driver.LIMITS.values()), driver.DRIVER_SECONDS)
        self.assertLess(driver.DRIVER_SECONDS, 5 * 60)


if __name__ == "__main__":
    unittest.main()
