"""Exercise the frozen Intel lane using contained POSIX fixtures."""

import contextlib
from dataclasses import replace
from hashlib import sha256
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import struct
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import p14_d23 as d
import p14_d23_checks as checks
import p14_d23_intel as intel
from p14_d23 import ProcessObservation


def queue():
    return {"initial": [0, 0], "peak": [1000, 5], "enqueued": [1000, 5], "dequeued": [1000, 5],
            "first_dequeue_us": 10, "last_dequeue_us": 300, "arrivals": [5, 0, 0, 0], "notifies": 6,
            "waits": 2, "wakes": 2, "max_wait_us": 40, "close_code": 2, "overflow": None}


class IntelCoverage(unittest.TestCase):
    def run_lane(self, case):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        lane = d.Lane({"RUNNER_TEMP": str(folder)})
        diagnostic = "e" * 40
        trees = {False: "a" * 40, True: "f" * 40}
        binaries = {}
        commands = []
        status = ProcessObservation(0, 0.1, None, "PROCESS_GROUP_SUPERVISED")
        selections = {False: checks.PTY_BASELINE_REQUIRED, True: checks.PTY_REQUIRED}
        toolchain = folder / "toolchain"
        toolchain.mkdir()
        lane.rustc, lane.cargo = toolchain / "rustc", toolchain / "cargo"
        rustdoc = toolchain / "rustdoc"
        for binary in (lane.rustc, lane.cargo, rustdoc):
            binary.write_bytes(binary.name.encode())
        lane.env.update(RUSTC=str(lane.rustc), CARGO=str(lane.cargo), RUSTDOC=str(rustdoc), RUSTC_WRAPPER="", RUSTC_WORKSPACE_WRAPPER="")
        lane.compiler_sha256 = {"rustc": d.digest(lane.rustc), "cargo": d.digest(lane.cargo), "rustdoc": d.digest(rustdoc)}
        expected_argv = ["test", "--message-format=json", "--locked", "-p", "factory-runtime", "--lib", "-j", "1", "--no-run"]

        def source(_):
            lane.source, lane.worktree = lane.work / "diagnostic", lane.work / "source"
            for checkout in (lane.source, lane.worktree):
                entry = checkout / "crates/factory-runtime/src/lib.rs"
                entry.parent.mkdir(parents=True)
                entry.write_bytes(b"disposable source")
            return None, {"candidate": d.CANDIDATE, "candidateTree": trees[False],
                          "diagnostic": diagnostic, "diagnosticTree": trees[True],
                          "runtimeSources": {"baseline": d.CANDIDATE, "instrumented": diagnostic}}

        def command(argv, *, cwd, timeout, env=None, **_):
            instrumented = cwd == lane.source
            self.assertIn(cwd, (lane.worktree, lane.source))
            self.assertGreater(timeout, 0)
            if argv[0] == lane.git:
                if argv[3] == "status":
                    state = b" M changed\n" if case == "dirty-baseline" and not instrumented else b""
                    return status, state
                head = diagnostic if instrumented else d.CANDIDATE
                if case == "wrong-source" and instrumented:
                    head = d.R21
                return status, f"{head}\n{trees[instrumented]}\n".encode()
            if argv[0] == lane.cargo:
                self.assertEqual((env["CARGO"], env["RUSTC"]), (str(lane.cargo), str(lane.rustc)))
                target = Path(env["CARGO_TARGET_DIR"])
                self.assertEqual(target, lane.work / ("target-instrumented" if instrumented else "target-baseline"))
                src = cwd / "crates/factory-runtime/src/lib.rs"
                info = {"src_path": str(src), "name": "factory_runtime", "kind": ["lib"], "test": True}
                if argv[1] == "metadata":
                    package = {"id": "runtime", "name": "factory-runtime", "targets": [info]}
                    return status, json.dumps({"packages": [package], "workspace_members": ["runtime"]}).encode()
                self.assertEqual(argv[1:], expected_argv)
                commands.append(("build", instrumented))
                if case == ("instrumented-failure" if instrumented else "baseline-failure"):
                    return ProcessObservation(13, 0.1, None, status.cleanup), b""
                binary = target / "debug/deps/factory_runtime-a52310fdcb2f0ae1"
                binary.parent.mkdir(parents=True)
                binary.write_bytes(b"test-binary-observed" if instrumented else b"test-binary-baseline")
                binaries[instrumented] = binary
                if case == "outside-baseline-target" and not instrumented:
                    outside = folder / binary.name
                    binary.replace(outside)
                    binary = outside
                if case == "cross-binary" and instrumented:
                    binary = binaries[False]
                if case == "cross-source" and instrumented:
                    info["src_path"] = str(lane.worktree / src.relative_to(cwd))
                if case == "missing-binary" and instrumented:
                    binary.unlink()
                events = [{"reason": "compiler-artifact", "profile": {"test": True}, "target": info,
                           "executable": str(binary), "fresh": case == "stale-artifact" and instrumented},
                          {"reason": "build-finished", "success": True}]
                return status, b"\n".join(json.dumps(event).encode() for event in events)
            self.assertEqual(argv[0], binaries[instrumented])
            if argv[1] == "--list":
                if case == "changed-executable" and instrumented:
                    binaries[instrumented].write_bytes(b"replaced after build")
                return status, b"\n".join(f"{name}: test".encode() for name in sorted(selections[instrumented]))
            commands.append(("run", instrumented, tuple(argv[1:])))
            count = 1 if "--exact" in argv else len(selections[instrumented])
            original = dict.fromkeys(checks.PTY_FIELDS, 1) | {"bytes": 2_500_000, "burst_bytes": 280 * 8192,
                                                            "healthy_overflow": 0}
            evidence = [f"test {checks.PTY} ... ok",
                        *(f"ASF_QA_DETAIL:pty.{name}={value}" for name, value in original.items())]
            if instrumented:
                observed = {"healthy": queue(), "slow": queue() | {"overflow": [2, 1024, 256, 200, 2000], "close_code": 1},
                            "persisted_success": True, "burst_bytes": 280 * 8192,
                            "terminal_released": True, "fixture_removed": True, "resume": True, "alive": True}
                evidence.append(checks.PTY_PREFIX.decode() + json.dumps(observed))
            evidence.append(f"test result: ok. {count} passed; 0 failed; 0 ignored; 0 measured; 0 filtered out;")
            return status, "\n".join(evidence).encode()

        file_digest = d.digest
        with (
            patch.object(lane, "verify_source", side_effect=source),
            patch.object(lane, "prepare_toolchain", return_value=(None, {"host": lane.target})),
            patch.object(d, "runner_identity", return_value={}),
            patch.object(lane, "command", side_effect=command),
            patch.object(lane, "cleanup", return_value=(None, {"ownedWorkspaceRemoved": True})),
            patch.object(checks, "checkout_inventory", return_value={}),
            patch.object(d, "digest", side_effect=lambda path, _: file_digest(path)),
            patch.object(checks, "digest", side_effect=lambda path, _: file_digest(path)),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            result = lane.execute(checks.intel_pty)
        records = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual({row["step"] for row in records[:-1]}, set(d.RECEIPTS))
        self.assertEqual(records[-1]["state"], "PASS" if case == "pass" else "FAIL",
                         [(row["step"], row["classification"]) for row in records[:-1] if row["state"] == "FAIL"])
        self.assertEqual(result, int(case != "pass"))
        return lane.rows, commands

    def test_dual_sources_and_pinned_compiler_bind_distinct_executables_to_matrix(self):
        rows, commands = self.run_lane("pass")
        baseline = rows["runtime-baseline-build"]["evidence"]
        instrumented = rows["runtime-build"]["evidence"]
        self.assertEqual(baseline["sourceCommit"], d.CANDIDATE)
        self.assertNotEqual(baseline["sourceCommit"], instrumented["sourceCommit"])
        self.assertNotEqual(baseline["executableSha256"], instrumented["executableSha256"])
        self.assertEqual(baseline["compilerBinding"], instrumented["compilerBinding"])
        self.assertEqual(baseline["host"], "x86_64-apple-darwin")
        self.assertEqual([cmd for cmd in commands if cmd[0] == "build"], [("build", False), ("build", True)])
        self.assertEqual([cmd[2] for cmd in commands if cmd[:2] == ("run", False)],
                         [("--test-threads=1", "--show-output"), ("--show-output",), ("terminal", "--show-output")])
        self.assertEqual([cmd[2] for cmd in commands if cmd[:2] == ("run", True)],
                         [("--exact", checks.PTY, "--show-output")] * 5 + [("terminal", "--show-output")] * 5)
        for row in ("runtime-serial", "runtime-normal", "pty-baseline-contended", *d.FRESH, *d.CONTENDED):
            actual = rows[row]["evidence"]
            expected = instrumented if row in d.FRESH + d.CONTENDED else baseline
            self.assertEqual(actual["executableSha256"], expected["executableSha256"])
            self.assertEqual(actual["sourceCommit"], expected["sourceCommit"])
            self.assertEqual(rows[row]["processCleanup"], "PROCESS_GROUP_SUPERVISED")

    def test_each_failed_build_blocks_only_its_controls(self):
        for case, valid, failed in (("baseline-failure", d.FRESH + d.CONTENDED, ("runtime-serial", "runtime-normal", "pty-baseline-contended")),
                                    ("instrumented-failure", ("runtime-serial", "runtime-normal", "pty-baseline-contended"), d.FRESH + d.CONTENDED)):
            with self.subTest(case=case):
                rows, _ = self.run_lane(case)
                self.assertEqual([rows[step]["state"] for step in valid], ["PASS"] * len(valid))
                self.assertEqual([rows[step]["state"] for step in failed], ["BLOCKED"] * len(failed))

    def test_crossed_stale_and_wrong_source_artifacts_fail_closed(self):
        for case in ("cross-binary", "cross-source", "stale-artifact", "wrong-source", "missing-binary"):
            with self.subTest(case=case):
                rows, commands = self.run_lane(case)
                self.assertEqual(rows["runtime-build"]["state"], "FAIL")
                self.assertEqual(rows["runtime-serial"]["state"], "PASS")
                self.assertFalse(any(command[:2] == ("run", True) for command in commands))
        rows, commands = self.run_lane("outside-baseline-target")
        self.assertEqual(rows["runtime-baseline-build"]["classification"], "TEST_EXECUTABLE_REJECTED")
        self.assertEqual(rows["pty-fresh-1"]["state"], "PASS")
        self.assertFalse(any(command[:2] == ("run", False) for command in commands))

    def test_changed_binary_and_dirty_baseline_are_rejected(self):
        rows, _ = self.run_lane("changed-executable")
        self.assertEqual(rows["runtime-inventory"]["state"], "PASS")
        self.assertEqual(rows["pty-fresh-1"]["classification"], "TEST_EXECUTABLE_REJECTED")
        self.assertEqual(rows["runtime-normal"]["state"], "PASS")
        rows, _ = self.run_lane("dirty-baseline")
        self.assertEqual(rows["runtime-baseline-build"]["classification"], "SOURCE_REJECTED")
        self.assertEqual(rows["pty-baseline-contended"]["state"], "BLOCKED")
        self.assertEqual(rows["pty-fresh-1"]["state"], "PASS")


@unittest.skipUnless(os.name == "posix", "requires descriptor-relative POSIX operations")
class RustupDiscovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve(strict=True)
        self.home = self.root / "home"
        self.brew = self.root / "brew"
        self.home.mkdir()
        self.brew.mkdir()
        self.keg = self.brew / "Cellar/rustup/1.29.0"
        self.wrapper = self.keg / "bin/rustup-init"
        self.binary = self.keg / "libexec/bin/rustup-init"
        self.native_alias = self.binary.with_name("rustup")
        self.home_link = self.home / ".cargo/bin/rustup"
        self.opt_link = self.brew / "opt/rustup"
        self.global_link = self.brew / "bin/rustup"

    @staticmethod
    def macho(cpu=0x01000007, kind=2):
        return (struct.pack("<8I", 0xFEEDFACF, cpu, 3, kind, 1, 24, 0, 0)
                + struct.pack("<IIQQ", 0x80000028, 24, 56, 0))

    @staticmethod
    def file(path, data, mode=0o755):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.chmod(0o755) if path.exists() else None
        path.write_bytes(data)
        path.chmod(mode)
        return path

    @staticmethod
    def link(path, target):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target)

    def text(self, target, *, spaces=2):
        return (
            f'#!/bin/bash\nRUSTUP_OVERRIDE_UNIX_FALLBACK_SETTINGS="{self.brew / "etc/rustup/settings.toml"}" '
            f'exec "{target}"' + " " * spaces + '"$@"\n'
        ).encode()

    def formula(self, *, home=True):
        self.file(self.binary, self.macho())
        self.link(self.native_alias, "rustup-init")
        self.file(self.wrapper, self.text(self.binary), 0o555)
        brew_alias = self.wrapper.with_name("rustup")
        self.link(brew_alias, "rustup-init")
        self.link(self.opt_link, "../Cellar/rustup/1.29.0")
        self.link(self.global_link, "../Cellar/rustup/1.29.0/bin/rustup")
        if home:
            self.link(self.home_link, brew_alias)

    def discover(self):
        return intel.discover(self.home, self.brew)

    def rejected(self, code, predicate=None):
        with self.assertRaises(intel.RustupError) as found:
            self.discover()
        self.assertEqual(found.exception.code, code)
        if predicate is not None:
            self.assertEqual(found.exception.predicate, predicate)
        return found.exception.evidence

    def test_formula_alias_selects_and_rechecks_native_binary_for_each_candidate(self):
        self.formula()
        for expected in ("HOME", "BREW_OPT", "BREW_BIN"):
            proof = self.discover()
            self.assertEqual(proof.path, self.binary)
            self.assertEqual(proof.digest, sha256(self.macho()).hexdigest())
            self.assertEqual(proof.format, "MACH_O_X86_64")
            last = proof.observations[-1]
            self.assertEqual((last["candidate"], last["layout"], last["linkHops"]),
                             (expected, "BIN_RUSTUP_INIT", 2))
            self.assertTrue(last["wrapperVerified"] and last["sameKegAlias"])
            proof.recheck()
            self.assertTrue(proof.matches_version("1.29.0"))
            self.assertFalse(proof.matches_version("1.29.1"))
            if expected != "BREW_BIN":
                (self.home_link if expected == "HOME" else self.opt_link).unlink()
        self.assertNotIn(str(self.root), json.dumps(proof.evidence()))

    @unittest.skipUnless(os.environ.get("D23_LEGACY_POLICY"), "set the exact D21 implementation for the historical comparison")
    def test_same_fixture_rejected_by_exact_d21_before_d23_accepts(self):
        spec = importlib.util.spec_from_file_location("d21_frozen_intel", os.environ["D23_LEGACY_POLICY"])
        baseline = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = baseline
        spec.loader.exec_module(baseline)
        self.formula()
        with self.assertRaises(baseline.RustupError) as error:
            baseline.discover(self.home, self.brew)
        self.assertEqual((error.exception.code, error.exception.home_state),
                         ("RUSTUP_PREFIX_REJECTED", "RUSTUP_PREFIX_REJECTED"))
        self.assertEqual(self.discover().path, self.binary)

    def test_legacy_bin_rustup_wrapper_and_direct_home_binary(self):
        self.formula(home=False)
        old_wrapper = self.wrapper.with_name("rustup")
        old_wrapper.unlink()
        self.file(old_wrapper, self.text(self.native_alias), 0o555)
        proof = self.discover()
        self.assertEqual((proof.path, proof.observations[-1]["layout"]), (self.binary, "BIN_RUSTUP"))
        proof.recheck()
        self.file(self.home_link, self.macho())
        proof = self.discover()
        self.assertEqual((proof.path, proof.origin), (self.home_link, "HOME"))
        proof.recheck()

    def test_direct_invocation_uses_rustup_argv_zero_without_executing_wrapper(self):
        self.formula()
        proof = self.discover()
        with (patch.object(os, "execv") as launch,
              patch.object(sys, "argv", ["-c", str(proof.path), "--version"])):
            exec(intel.EXECUTE_RUSTUP, {})
        launch.assert_called_once_with(str(self.binary), ["rustup", "--version"])

    def test_wrong_command_cross_keg_target_and_wrong_same_keg_member(self):
        self.formula()
        for data in (self.text(self.binary) + b"echo unexpected\n",
                     self.text(self.keg.with_name("1.29.1") / "libexec/bin/rustup-init"),
                     self.text(self.native_alias),
                     self.macho()):
            with self.subTest(payload_length=len(data)):
                self.file(self.wrapper, data)
                self.rejected("RUSTUP_WRAPPER_TARGET_REJECTED", "UNEXPECTED_ENV_SCRIPT_OR_MEMBER")

    def test_verified_target_and_alias_must_resolve_to_the_same_member(self):
        self.formula()
        self.native_alias.unlink()
        self.file(self.native_alias, self.macho())
        self.rejected("RUSTUP_WRAPPER_TARGET_REJECTED", "RUSTUP_ALIAS_DISAGREES_WITH_WRAPPER")

    def test_containment_rejects_cross_keg_and_outside_links_before_lookup(self):
        self.formula()
        self.native_alias.unlink()
        cross = self.keg.with_name("1.29.1") / "libexec/bin/rustup-init"
        outside = self.file(self.root / "outside" / "rustup-init", self.macho())
        for destination in (cross, outside):
            with self.subTest(destination=destination.name):
                self.link(self.native_alias, destination)
                with patch.object(intel, "lstat", wraps=intel.lstat) as calls:
                    self.rejected("RUSTUP_WRAPPER_TARGET_REJECTED", "LINK_DESTINATION_OUTSIDE_EXPECTED_KEG")
                    self.assertNotIn(destination, [call.args[0] for call in calls.call_args_list])
                self.native_alias.unlink()
        self.assertEqual(outside.read_bytes(), self.macho())

    def test_absence_broken_link_unexpected_member_and_wrong_keg(self):
        self.rejected("RUSTUP_HOMEBREW_MISSING")
        self.formula()
        self.native_alias.unlink()
        self.rejected("RUSTUP_WRAPPER_TARGET_REJECTED", "LIBEXEC_MEMBER_MISSING")
        self.link(self.native_alias, "removed")
        self.rejected("RUSTUP_BROKEN_LINK", "LINK_MEMBER_MISSING")
        odd = self.file(self.keg / "bin/other", self.macho())
        self.opt_link.unlink()
        self.home_link.unlink()
        self.global_link.unlink()
        self.link(self.global_link, odd)
        self.rejected("RUSTUP_PREFIX_REJECTED", "UNEXPECTED_CELLAR_MEMBER")
        self.global_link.unlink()
        bad_revision = self.file(self.keg.with_name("1.29.0_1") / "bin/rustup-init", self.text(self.binary))
        self.link(self.global_link, bad_revision)
        self.rejected("RUSTUP_PREFIX_REJECTED", "RUSTUP_INIT_KEG_NOT_PINNED")

    def test_wrong_ownership_and_world_or_group_write_permissions_are_rejected(self):
        self.formula()
        with self.assertRaises(intel.RustupError) as error:
            intel.trusted_entry(SimpleNamespace(st_uid=9002, st_mode=0o100755), {0, 9001})
        self.assertEqual(error.exception.code, "RUSTUP_OWNERSHIP_REJECTED")
        self.wrapper.chmod(0o757)
        self.rejected("RUSTUP_WRITABLE_BOUNDARY", "WORLD_WRITABLE")
        self.wrapper.chmod(0o775)
        with patch.object(intel, "trusted_group", return_value=False):
            self.rejected("RUSTUP_WRITABLE_BOUNDARY", "GROUP_WRITABLE_WITHOUT_TRUST")

    def test_mach_o_format_architecture_and_bounded_universal_member(self):
        self.formula()
        for body, code in ((b"unexpected native file", "RUSTUP_FORMAT_REJECTED"),
                           (self.macho(cpu=0x0100000C), "RUSTUP_ARCHITECTURE_REJECTED"),
                           (self.macho(kind=6), "RUSTUP_FORMAT_REJECTED")):
            self.file(self.binary, body)
            self.rejected(code)
        thin = self.macho()
        universal = struct.pack(">7I", 0xCAFEBABE, 1, 0x01000007, 3, 32, len(thin), 0) + bytes(4) + thin
        self.file(self.binary, universal)
        self.assertEqual(self.discover().format, "MACH_O_UNIVERSAL_X86_64")

    def test_recheck_rejects_valid_but_changed_wrapper_and_changed_native_bytes(self):
        self.formula()
        proof = self.discover()
        self.file(self.wrapper, self.text(self.binary, spaces=1))
        with self.assertRaises(intel.RustupError) as error:
            proof.recheck()
        self.assertEqual(error.exception.code, "RUSTUP_IDENTITY_CHANGED")
        proof = self.discover()
        self.file(self.binary, self.macho() + b"different")
        with self.assertRaises(intel.RustupError) as error:
            proof.recheck()
        self.assertEqual(error.exception.code, "RUSTUP_IDENTITY_CHANGED")

    def test_lookup_and_digest_have_enforced_wall_clock_bounds(self):
        self.formula()
        with self.assertRaises(intel.RustupError) as error:
            with intel.provenance_deadline(0.01, "RUSTUP_DISCOVERY_TIMEOUT"):
                with patch.object(intel, "lstat", side_effect=lambda _: time.sleep(0.25)):
                    self.discover()
        self.assertEqual(error.exception.code, "RUSTUP_DISCOVERY_TIMEOUT")
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))

    def test_actual_preparation_controls_both_source_contexts_and_preserves_receipts(self):
        self.formula()
        cases = {
            "source-tar-version": "VERIFIED", "tag-version": "VERIFIED",
            "wrong-keg-version": "RUSTUP_KEG_VERSION_MISMATCH", "other-version-output": "RUSTUP_IDENTITY_INVALID",
            "provision-timeout": "TOOLCHAIN_PROVISION_TIMEOUT", "provision-failed": "TOOLCHAIN_PROVISION_NONZERO_EXIT",
            "launch-failed": "RUSTUP_LAUNCH_FAILURE", "invalid-native": "RUSTUP_ARCHITECTURE_REJECTED",
        }
        for label, expected in cases.items():
            with self.subTest(label=label):
                self.file(self.binary, self.macho(cpu=0x0100000C) if label == "invalid-native" else self.macho())
                lane = d.Lane({"RUSTC": "unverified", "CARGO_HOME": "unverified", "RUSTUP_TOOLCHAIN": "stable",
                               "DYLD_INSERT_LIBRARIES": "unverified"})
                lane.work = self.root / label
                lane.work.mkdir()
                lane.source = lane.work / "instrumented"
                lane.worktree = lane.work / "source"
                lane.source.mkdir()
                lane.worktree.mkdir()
                diagnostic = "b" * 40
                lane.rows = {"runner": {"state": "PASS"}, "source": {"state": "PASS", "evidence": {
                    "diagnostic": diagnostic, "candidateTree": "c" * 40, "diagnosticTree": "d" * 40,
                    "runtimeSources": {"baseline": d.CANDIDATE, "instrumented": diagnostic},
                }}}
                calls, builds = [], []
                pin = f"{d.VERSION}-{d.TARGET}"
                tools = lane.work / "rustup/toolchains" / pin / "bin"
                normal = ProcessObservation(0, 0.001, None, "PROCESS_GROUP_SUPERVISED")
                version_tail = " (aaaaaaaaa 2026-08-24)"

                def command(argv, *, timeout):
                    calls.append(argv)
                    if argv[0] == sys.executable:
                        self.assertEqual(argv[1:6], ["-I", "-B", "-c", intel.EXECUTE_RUSTUP, self.binary])
                        args = argv[6:]
                        if args == ["--version"]:
                            if label == "launch-failed":
                                return replace(normal, exit=126), intel.RUSTUP_EXECVE_FAILED
                            if label == "other-version-output":
                                return normal, b"rustup 1.29.0 (unexpected detail)"
                            version = "1.29.1" if label == "wrong-keg-version" else "1.29.0"
                            trailer = version_tail if label == "tag-version" else " (2026-08-24)"
                            return normal, f"rustup {version}{trailer}\ninfo: compiler pending\n".encode()
                        if args[:2] == ["toolchain", "install"]:
                            self.assertEqual(args, ["toolchain", "install", pin, "--profile", "minimal", "--component",
                                                    "clippy", "--component", "rustfmt", "--no-self-update"])
                            self.assertLessEqual(timeout, 240)
                            if label == "provision-timeout":
                                return replace(normal, exit=-9, problem="TIMEOUT"), b""
                            if label == "provision-failed":
                                return replace(normal, exit=2), b""
                            for name in ("cargo", "rustc", "rustdoc"):
                                self.file(tools / name, self.macho())
                            return normal, b""
                        if args[0] == "component":
                            return normal, "\n".join(f"{part}-{d.TARGET}" for part in d.COMPONENTS).encode()
                        self.assertEqual(args[:-1], ["which", "--toolchain", pin])
                        return normal, str(tools / args[-1]).encode()
                    name = argv[0].name
                    content = f"{name} {d.VERSION}{version_tail}"
                    if name == "rustc":
                        content += "\ncommit-hash: " + "a" * 40 + "\nrelease: " + d.VERSION + "\nhost: " + d.TARGET
                    return normal, content.encode()

                def source_bound_build(checkout, *_):
                    builds.append(checkout)
                    raise d.Rejected("CONTROL_BUILD_REACHED")

                with (patch.object(d, "discover", side_effect=lambda _: self.discover()),
                      patch.object(lane, "command", side_effect=command),
                      patch.object(lane, "verify_checkout", side_effect=source_bound_build),
                      contextlib.redirect_stdout(io.StringIO()) as output):
                    lane.step("toolchain", lane.prepare_toolchain, depends=("source", "runner"))
                    checks.intel_pty(lane)
                self.assertNotIn(str(self.root), output.getvalue())
                self.assertEqual(lane.rows["toolchain"]["classification"], expected)
                self.assertEqual(builds, [lane.worktree, lane.source] if expected == "VERIFIED" else [])
                if expected == "VERIFIED":
                    proof = lane.rows["toolchain"]["evidence"]
                    self.assertEqual(proof["pin"], pin)
                    self.assertEqual(proof["discovery"][0]["layout"], "BIN_RUSTUP_INIT")
                    self.assertEqual(str(tools / "rustdoc"), lane.env["RUSTDOC"])
                    self.assertEqual(str(tools / "rustc"), lane.env["RUSTC"])
                    self.assertEqual(str(tools / "cargo"), lane.env["CARGO"])
                    self.assertEqual(lane.env["RUSTUP_DIST_SERVER"], d.DIST_SERVER)
                    self.assertNotIn("DYLD_INSERT_LIBRARIES", lane.env)
                else:
                    self.assertEqual([lane.rows[key]["state"] for key in ("runtime-build", "runtime-baseline-build")],
                                     ["BLOCKED", "BLOCKED"])
                if label == "invalid-native":
                    self.assertEqual(calls, [])


class Coverage(unittest.TestCase):
    def test_approval_scope_and_budget(self):
        workflow = (d.ROOT / ".github/workflows/p14-d23.yml").read_text(encoding="utf-8")
        self.assertIn("branches: [codex/v2-p14-d23-diagnostics]", workflow)
        self.assertIn("github.event.created && github.run_attempt == 1", workflow)
        self.assertIn("github.repository_id == '1331414491'", workflow)
        self.assertIn("permissions:\n  contents: read", workflow)
        self.assertIn("persist-credentials: false", workflow)
        self.assertEqual(workflow.count("runs-on:"), 1)
        self.assertIn("runs-on: macos-15-intel\n    timeout-minutes: 69", workflow)
        self.assertNotRegex(workflow, r"upload-artifact|actions/cache|workflow_dispatch|self-hosted|secrets\.")
        self.assertEqual(len(d.RECEIPTS), 21)
        self.assertEqual(len(set(d.RECEIPTS)), 21)
        self.assertEqual(sum(d.stage_budget(step) for step in d.RECEIPTS), 3685)
        self.assertEqual(d.TOTAL, 3720)

    def test_trigger_blocks_commands_on_wrong_attempt_or_noncreation(self):
        lane = d.Lane({"GITHUB_REPOSITORY": d.REPOSITORY, "GITHUB_REPOSITORY_ID": d.REPOSITORY_ID,
                       "GITHUB_REF": d.REF, "GITHUB_EVENT_NAME": "push", "GITHUB_RUN_ATTEMPT": "2"})
        with patch.object(lane, "command") as command:
            with self.assertRaises(d.Rejected) as rejected:
                lane.verify_source(time.monotonic())
        self.assertEqual(rejected.exception.code, "TRIGGER_REJECTED")
        command.assert_not_called()
        with tempfile.TemporaryDirectory() as root:
            event = Path(root) / "event.json"
            revision = "a" * 40
            event.write_text(json.dumps({"created": False, "deleted": False, "ref": d.REF, "after": revision}))
            lane.parent.update(GITHUB_RUN_ATTEMPT="1", GITHUB_EVENT_PATH=str(event), GITHUB_SHA=revision)
            with patch.object(lane, "command") as command:
                with self.assertRaises(d.Rejected) as rejected:
                    lane.verify_source(time.monotonic())
            self.assertEqual(rejected.exception.code, "TRIGGER_REJECTED")
            command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
