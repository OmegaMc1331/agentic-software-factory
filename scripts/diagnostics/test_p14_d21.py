"""Targeted cleanup, discovery, execution-provenance, and workflow contracts."""

import contextlib
import ctypes
from dataclasses import replace
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import p14_d21 as d
import p14_d21_checks as checks
import p14_d21_cleanup as cleanup
import p14_d21_intel as intel
from p14_d21_toolchain import ProcessObservation, VERSION, run_owned, tool_environment


def queue():
    return {"initial": [0, 0], "peak": [1000, 5], "enqueued": [1000, 5], "dequeued": [1000, 5],
            "first_dequeue_us": 10, "last_dequeue_us": 300, "arrivals": [5, 0, 0, 0], "notifies": 6,
            "waits": 2, "wakes": 2, "max_wait_us": 40, "close_code": 2, "overflow": None}


@unittest.skipUnless(os.name == "nt", "requires native Windows filesystem behavior")
class WindowsCleanup(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.work = cleanup.Workspace.create(self.parent)

    def tearDown(self):
        if self.work.root.exists():
            result = cleanup.remove_workspace(self.work, 10)
            self.assertEqual(result["classification"], "CLEANUP_COMPLETE")

    def locked_file(self):
        file = self.work.root / "owned-lock"
        file.write_bytes(b"fixture")
        tree = cleanup.WindowsTree(time.monotonic() + 10)
        handle = tree.api.CreateFileW(str(file), 0x80000000, 0,
                                      None, cleanup.OPEN_EXISTING, 0, None)
        self.assertNotEqual(handle, cleanup.INVALID_HANDLE)
        return tree.api, handle

    def test_native_build_layouts_and_read_only_hardlinks_preserve_external_attributes(self):
        outside = self.parent / "sentinel"
        outside.write_bytes(b"external fixture")
        for folder in ("target/release/deps", "rustup/toolchains/pinned/bin", "cargo/registry/src/package",
                       "node_modules/package/lib"):
            directory = self.work.root / folder
            directory.mkdir(parents=True)
            (directory / "owned-file").write_bytes(b"owned")
        artifact = self.work.root / "target/release/deps/owned-file"
        os.link(artifact, artifact.with_name("owned-alias"))
        os.link(outside, artifact.with_name("external-alias"))
        artifact.chmod(stat.S_IREAD)
        outside.chmod(stat.S_IREAD)
        try:
            expected = outside.stat()
            result = cleanup.remove_workspace(self.work, 8)
            self.assertEqual(result["classification"], "CLEANUP_COMPLETE")
            self.assertEqual(result["counts"]["readOnlyRemoved"], 3)
            self.assertEqual(result["counts"]["hardLinksUnlinked"], 2)
            self.assertEqual(outside.read_bytes(), b"external fixture")
            self.assertEqual((outside.stat().st_ino, outside.stat().st_file_attributes),
                             (expected.st_ino, expected.st_file_attributes))
            self.assertIsNone(cleanup.present(self.work.root))
        finally:
            outside.chmod(stat.S_IWRITE)

    def test_native_long_nested_path(self):
        directory = self.work.root.joinpath(*("section-" + "x" * 85 + str(n) for n in range(4)))
        native = "\\\\?\\" + str(directory)
        os.makedirs(native)
        with open(native + "\\artifact", "xb") as stream:
            stream.write(b"owned")
        self.assertGreater(len(str(directory)), 260)
        self.assertTrue(cleanup.remove_workspace(self.work, 8)["ownedWorkspaceRemoved"])

    def test_transient_exclusive_lock_recovers(self):
        api, handle = self.locked_file()
        attempted = threading.Event()
        opened = api.CreateFileW

        def observed_open(path, *args):
            result = opened(path, *args)
            if path.endswith("owned-lock") and result == cleanup.INVALID_HANDLE:
                attempted.set()
            return result

        release = threading.Thread(target=lambda: (attempted.wait(3), api.CloseHandle(handle)), daemon=True)
        release.start()
        tree = cleanup.WindowsTree(time.monotonic() + 8)
        tree.api.CreateFileW = observed_open
        try:
            with patch.object(cleanup, "WindowsTree", return_value=tree):
                result = cleanup.remove_workspace(self.work, 8)
            self.assertTrue(attempted.is_set())
            self.assertTrue(result["ownedWorkspaceRemoved"])
            self.assertGreaterEqual(result["counts"]["sharingRetries"], 1)
        finally:
            release.join(4)

    def test_persistent_exclusive_lock_fails_with_workspace_remaining(self):
        api, handle = self.locked_file()
        try:
            result = cleanup.remove_workspace(self.work, 5)
            self.assertEqual((result["classification"], result["numericError"]),
                             ("CLEANUP_SHARING_VIOLATION", 32))
            self.assertFalse(result["ownedWorkspaceRemoved"])
            self.assertTrue((self.work.root / "owned-lock").is_file())
        finally:
            api.CloseHandle(handle)

    def test_junction_is_rejected_without_traversal(self):
        import _winapi

        external = self.parent / "external"
        external.mkdir()
        sentinel = external / "preserve"
        sentinel.write_bytes(b"outside")
        junction = self.work.root / "junction"
        _winapi.CreateJunction(str(external), str(junction))
        try:
            result = cleanup.remove_workspace(self.work, 5)
            self.assertEqual(result["classification"], "CLEANUP_UNSAFE_REPARSE")
            self.assertFalse(result["ownedWorkspaceRemoved"])
            self.assertEqual(sentinel.read_bytes(), b"outside")
            self.assertTrue(junction.is_junction())
        finally:
            junction.rmdir()

    def test_false_ownership_and_wrong_parent_are_rejected(self):
        payload = self.work.root / "keep"
        payload.write_bytes(b"owned")
        wrong = replace(self.work, identity=self.work.identity | {"workspace": self.work.identity["control"]})
        outside = replace(self.work, parent=self.work.parent.parent)
        self.assertEqual(cleanup.remove_workspace(wrong, 5)["classification"], "CLEANUP_INVALID_OWNERSHIP")
        self.assertEqual(cleanup.remove_workspace(outside, 5)["classification"], "CLEANUP_PATH_CONTAINMENT_REJECTED")
        self.assertEqual(payload.read_bytes(), b"owned")

    def test_timeout_preserves_workspace_and_owned_process_is_reaped(self):
        api, handle = self.locked_file()
        try:
            result = cleanup.remove_workspace(self.work, 0.02)
            self.assertEqual(result["classification"], "CLEANUP_TIMEOUT")
            self.assertFalse(result["ownedWorkspaceRemoved"])
        finally:
            api.CloseHandle(handle)
        marker = self.work.root / "child-started"
        child = ("from pathlib import Path\nimport subprocess,sys,time\n"
                 "subprocess.Popen([sys.executable,'-I','-c','import time; time.sleep(20)'])\n"
                 "Path(sys.argv[1]).touch()\ntime.sleep(20)\n")
        result, _ = run_owned([sys.executable, "-I", "-B", "-c", child, marker], cwd=self.work.control,
                              environment=os.environ, timeout=2)
        self.assertTrue(marker.is_file())
        self.assertEqual((result.exit, result.problem, result.cleanup), (None, "TIMEOUT", "TREE_REAPED"))
        self.assertTrue(cleanup.remove_workspace(self.work, 5)["ownedWorkspaceRemoved"])

    def test_native_registered_worktree_cleanup_and_control_environment(self):
        repository = self.parent / "origin"
        repository.mkdir()
        self.assertTrue(shutil.which("git.exe"))
        lane = d.Lane("windows", dict(os.environ))
        lane.work, lane.workspace = self.work.root, self.work
        lane.worktree = self.work.root / "source"
        destination = repository / "scripts/diagnostics"
        destination.mkdir(parents=True)
        shutil.copyfile(cleanup.__file__, destination / Path(cleanup.__file__).name)

        hooks = self.parent / "empty-hooks"
        hooks.mkdir()

        def git(*args):
            return subprocess.check_output([lane.git, "-c", f"core.hooksPath={hooks}", "-C", repository, *args],
                                           env=lane.env, timeout=20)

        git("init", "--quiet", "--template=")
        git("add", "scripts")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        commit = git("rev-parse", "HEAD").strip().decode()
        git("worktree", "add", "--detach", lane.worktree, commit)
        self.assertIn(b"worktree " + lane.worktree.as_posix().encode(), git("worktree", "list", "--porcelain"))
        command = lane.command

        def check_environment(args, **kwargs):
            self.assertEqual(kwargs["cwd"], repository)
            for name in ("TEMP", "TMP", "TMPDIR"):
                self.assertEqual(kwargs["env"][name], str(self.work.control))
            return command(args, **kwargs)

        with patch.object(d, "ROOT", repository), patch.object(d, "CANDIDATE", commit), \
                patch.object(lane, "command", side_effect=check_environment):
            result, evidence = lane.cleanup(time.monotonic())
        self.assertEqual((result.exit, result.cleanup), (0, "TREE_REAPED"))
        self.assertTrue(evidence["ownedWorkspaceRemoved"] and evidence["worktreeRegistrationRemoved"])
        self.assertTrue(evidence["controlRemoved"])
        self.assertEqual(git("worktree", "list", "--porcelain").count(b"worktree "), 1)

    def test_persistent_failure_propagates_through_real_lane(self):
        api, handle = self.locked_file()
        lane = d.Lane("windows", dict(os.environ))
        lane.work, lane.workspace = self.work.root, self.work
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                lane.step("cleanup", lane.cleanup)
            row = lane.rows["cleanup"]
            self.assertEqual((row["state"], row["classification"], row["exit"], row["processCleanup"]),
                             ("FAIL", "CLEANUP_SHARING_VIOLATION", 1, "TREE_REAPED"))
            self.assertFalse(row["evidence"]["ownedWorkspaceRemoved"])
        finally:
            api.CloseHandle(handle)


class IntelCoverage(unittest.TestCase):
    def run_lane(self, case):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        lane = d.Lane("intel", {"RUNNER_TEMP": str(folder)})
        diagnostic = "e" * 40
        trees = {False: "a" * 40, True: "f" * 40}
        binaries = {}
        commands = []
        status = ProcessObservation(0, 0.1, None, "PROCESS_GROUP_SUPERVISED")
        selections = {False: checks.PTY_BASELINE_REQUIRED, True: checks.PTY_REQUIRED}
        toolchain = folder / "toolchain"
        toolchain.mkdir()
        lane.rustc, lane.cargo = toolchain / "rustc", toolchain / "cargo"
        for binary in (lane.rustc, lane.cargo):
            binary.write_bytes(binary.name.encode())
        lane.env.update(RUSTC=str(lane.rustc), CARGO=str(lane.cargo), RUSTC_WRAPPER="", RUSTC_WORKSPACE_WRAPPER="")
        lane.compiler_sha256 = {"rustc": d.digest(lane.rustc), "cargo": d.digest(lane.cargo)}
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
                    head = d.R20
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
        self.assertEqual({row["step"] for row in records[:-1]}, set(d.RECEIPTS["intel"]))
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


class IntelDiscovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home, self.brew = self.root / "home", self.root / "brew"
        self.home.mkdir()
        self.brew.mkdir()
        self.links = {}
        self.home_rustup = self.home / ".cargo/bin/rustup"
        self.keg = self.brew / "Cellar/rustup/1.29.3"
        self.thin = b"\xcf\xfa\xed\xfe" + struct.pack("<I", 0x01000007) + bytes(24)
        stat_path = Path.lstat

        def mode(path):
            if path in self.links:
                return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_uid=501)
            info = stat_path(path)
            if path.is_relative_to(self.root):
                fields = {name: getattr(info, name) for name in
                          ("st_dev", "st_ino", "st_size", "st_mode", "st_mtime_ns", "st_gid", "st_uid")}
                return SimpleNamespace(**(fields | {"st_mode": info.st_mode & ~0o022 | 0o111, "st_uid": 501}))
            return info

        fstat = os.fstat

        def fmode(fd):
            info = fstat(fd)
            return SimpleNamespace(**({name: getattr(info, name) for name in
                                       ("st_dev", "st_ino", "st_size", "st_mtime_ns")} |
                                      {"st_mode": info.st_mode & ~0o022 | 0o111}))

        # Model only mode/owner and symlink metadata. The real bounded path
        # walk, canonical file resolution, header, and digest reads still run.
        self.enterContext(patch.object(intel.os, "geteuid", create=True, return_value=501))
        self.enterContext(patch.object(Path, "lstat", mode))
        self.enterContext(patch.object(intel.os, "fstat", side_effect=fmode))
        readlink = os.readlink
        self.enterContext(patch.object(intel.os, "readlink", side_effect=lambda path, **parameters:
                                       str(self.links[Path(path)]) if Path(path) in self.links
                                       else readlink(path, **parameters)))

    def file(self, path, body=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.thin if body is None else body)
        return path

    def homebrew(self, *, wrapper=False):
        binary = self.file(self.keg / ("libexec/bin/rustup" if wrapper else "bin/rustup"))
        if wrapper:
            self.file(self.keg / "bin/rustup", b"#!/bin/bash\nexit 97\n")
        (self.brew / "opt").mkdir()
        self.links[self.brew / "opt/rustup"] = Path("../Cellar/rustup/1.29.3")
        return binary

    def test_home_and_universal_native_architectures(self):
        path = self.file(self.home_rustup)
        selection = intel.discover(self.home, self.brew)
        self.assertEqual((selection.path, selection.origin, selection.format), (path, "HOME", "MACH_O_X86_64"))
        self.assertEqual(selection.digest, sha256(self.thin).hexdigest())
        universal = (struct.pack(">IIIIIII", 0xCAFEBABE, 1, 0x01000007, 3, 32, len(self.thin), 0)
                     + bytes(4) + self.thin)
        self.file(path, universal)
        self.assertEqual(intel.discover(self.home, self.brew).format, "MACH_O_UNIVERSAL_X86_64")

    def test_absent_home_and_official_keg_symlink(self):
        binary = self.homebrew()
        selected = intel.discover(self.home, self.brew)
        self.assertEqual((selected.path, selected.origin, selected.home_state), (binary, "HOMEBREW", "HOME_MISSING"))
        selected.recheck()

    def test_formula_wrapper_resolves_same_keg_native_member_without_execution(self):
        binary = self.homebrew(wrapper=True)
        selected = intel.discover(self.home, self.brew)
        self.assertEqual((selected.path, selected.origin, selected.home_state),
                         (binary, "HOMEBREW_WRAPPED", "HOME_MISSING"))
        self.assertTrue(selected.matches_version("1.29.3"))
        self.assertFalse(selected.matches_version("1.29.2"))
        self.links[binary] = self.root / "escape"
        with self.assertRaises(intel.RustupError) as failure:
            intel.discover(self.home, self.brew)
        self.assertEqual(failure.exception.code, "RUSTUP_PREFIX_REJECTED")

    def test_pinned_runner_formula_alias_keeps_rustup_argv_zero(self):
        wrapper_member = self.homebrew(wrapper=True)
        binary = wrapper_member.with_name("rustup-init")
        wrapper_member.rename(binary)
        self.links[wrapper_member] = Path("rustup-init")
        selected = intel.discover(self.home, self.brew)
        self.assertEqual((selected.path, selected.origin), (binary, "HOMEBREW_WRAPPED"))
        selected.recheck()
        with patch.object(os, "execv") as launch, patch.object(sys, "argv", ["-c", str(binary), "--version"]):
            exec(intel.EXECUTE_RUSTUP, {})
        launch.assert_called_once_with(str(binary), ["rustup", "--version"])
        other_keg = self.file(self.keg.with_name("1.29.2") / "libexec/bin/rustup-init")
        self.links[wrapper_member] = other_keg
        with self.assertRaises(intel.RustupError) as failure:
            intel.discover(self.home, self.brew)
        self.assertEqual(failure.exception.code, "RUSTUP_PREFIX_REJECTED")

    def test_broken_and_escaping_symlinks_fail_closed(self):
        self.home_rustup.parent.mkdir(parents=True)
        self.links[self.home_rustup] = self.home / "missing"
        for target, category in ((self.home / "missing", "RUSTUP_BROKEN_LINK"),
                                 (self.root / "outside", "RUSTUP_PREFIX_REJECTED")):
            self.links[self.home_rustup] = target
            with self.assertRaises(intel.RustupError) as failure:
                intel.discover(self.home, self.brew)
            self.assertEqual(failure.exception.code, category)

    def test_path_shadow_wrong_format_and_wrong_architecture(self):
        shadow = self.file(self.root / "other/rustup")
        with patch.dict(os.environ, {"PATH": str(shadow.parent)}):
            with self.assertRaises(intel.RustupError) as failure:
                intel.discover(self.home, self.brew)
        self.assertEqual(failure.exception.code, "RUSTUP_HOMEBREW_MISSING")
        for payload, category in ((b"untrusted script", "RUSTUP_FORMAT_REJECTED"),
                                  (b"\xcf\xfa\xed\xfe" + struct.pack("<I", 0x0100000C) + bytes(24),
                                   "RUSTUP_ARCHITECTURE_REJECTED")):
            self.file(self.home_rustup, payload)
            with self.assertRaises(intel.RustupError) as failure:
                intel.discover(self.home, self.brew)
            self.assertEqual(failure.exception.code, category)

    def test_ownership_write_and_changed_digest(self):
        owned = {0, 501}
        with self.assertRaises(intel.RustupError) as failure:
            intel.trusted_entry(SimpleNamespace(st_mode=stat.S_IFREG | 0o777, st_uid=502), owned)
        self.assertEqual(failure.exception.code, "RUSTUP_OWNERSHIP_REJECTED")
        with self.assertRaises(intel.RustupError) as failure:
            intel.trusted_entry(SimpleNamespace(st_mode=stat.S_IFDIR | 0o777, st_uid=501), owned)
        self.assertEqual(failure.exception.code, "RUSTUP_WRITABLE_BOUNDARY")
        binary = self.homebrew()
        selection = intel.discover(self.home, self.brew)
        self.file(binary, self.thin + b"changed")
        with self.assertRaises(intel.RustupError) as failure:
            selection.recheck()
        self.assertEqual(failure.exception.code, "RUSTUP_IDENTITY_CHANGED")

    def test_actual_preparation_controls_both_runtime_builds(self):
        binary = self.homebrew(wrapper=True)
        cases = {
            "prepared": "VERIFIED",
            "malformed": "RUSTUP_IDENTITY_INVALID",
            "wrong-keg-version": "RUSTUP_IDENTITY_INVALID",
            "timeout": "TOOLCHAIN_PROBE_TIMEOUT",
            "nonzero": "TOOLCHAIN_PROBE_NONZERO_EXIT",
            "launch": "RUSTUP_LAUNCH_FAILURE",
            "changed": "RUSTUP_IDENTITY_CHANGED",
            "invalid": "RUSTUP_ARCHITECTURE_REJECTED",
        }
        for scenario, expected in cases.items():
            with self.subTest(scenario=scenario):
                self.file(binary, self.thin if scenario != "invalid" else
                          b"\xcf\xfa\xed\xfe" + struct.pack("<I", 0x0100000C) + bytes(24))
                lane = d.Lane("intel", {"RUSTC": "wrong", "RUSTC_WRAPPER": "wrong",
                                       "CARGO_BUILD_TARGET": "wrong", "RUSTUP_TOOLCHAIN": "stable"})
                lane.work = self.root / scenario
                lane.work.mkdir()
                lane.source = lane.work / "instrumented"
                lane.worktree = lane.work / "source"
                for checkout in (lane.source, lane.worktree):
                    checkout.mkdir()
                lane.rows = {key: {"state": "PASS"} for key in ("source", "runner")}
                calls = []
                attempted = []
                suffix = " (aaaaaaaaa 2026-12-01)"
                installed = f"{VERSION}-{lane.target}"
                tool_bin = lane.work / "rustup/toolchains" / installed / "bin"
                ok = ProcessObservation(0, 0.001, None, "PROCESS_GROUP_SUPERVISED")

                def command(argv, *, timeout):
                    calls.append(argv)
                    self.assertLessEqual(timeout, 240 if "install" in argv else 8)
                    if argv[0] == sys.executable:
                        self.assertEqual(argv[5], binary)
                        recipe = argv[6:]
                        if recipe == ["--version"]:
                            if scenario == "timeout":
                                return replace(ok, exit=None, problem="TIMEOUT"), b""
                            if scenario == "nonzero":
                                return replace(ok, exit=7), b""
                            if scenario == "launch":
                                return replace(ok, exit=126), intel.RUSTUP_EXECVE_FAILED
                            if scenario == "malformed":
                                return ok, b"invalid"
                            if scenario == "changed":
                                self.file(binary, self.thin + b"changed")
                            return ok, ("rustup " + ("1.28.0" if scenario == "wrong-keg-version" else "1.29.3")
                                        + suffix).encode()
                        if "install" in recipe:
                            self.assertEqual(recipe, ["toolchain", "install", installed, "--profile", "minimal",
                                                     "--component", "clippy", "--component", "rustfmt",
                                                     "--no-self-update"])
                            tool_bin.mkdir(parents=True)
                            for name in ("rustc", "cargo", "rustdoc"):
                                self.file(tool_bin / name)
                            return ok, b""
                        if recipe[0] == "component":
                            return ok, "\n".join(f"{part}-{lane.target}" for part in d.COMPONENTS).encode()
                        self.assertEqual(recipe[:-1], ["which", "--toolchain", installed])
                        return ok, str(tool_bin / recipe[-1]).encode()
                    name = argv[0].name
                    content = name + " " + VERSION + suffix
                    if name == "rustc":
                        content += "\ncommit-hash: " + "a" * 40 + "\nrelease: " + VERSION + "\nhost: " + lane.target
                    return ok, content.encode()

                def verify_checkout(source, *_):
                    attempted.append(source)
                    # The mocked compiler subprocess stops before any Cargo
                    # command; this confirms both real scheduler build entry
                    # points are reached after the actual preparation path.
                    raise d.Rejected("CONTROL_BUILD_REACHED")

                head = "b" * 40
                lane.rows["source"]["evidence"] = {"diagnostic": head, "diagnosticTree": "d" * 40,
                                                   "candidateTree": "c" * 40,
                                                   "runtimeSources": {"baseline": d.CANDIDATE, "instrumented": head}}
                discover = intel.discover
                with patch.object(d, "discover", side_effect=lambda _: discover(self.home, self.brew)), \
                        patch.object(lane, "command", side_effect=command), \
                        patch.object(lane, "verify_checkout", side_effect=verify_checkout), \
                        contextlib.redirect_stdout(io.StringIO()):
                    lane.step("toolchain", lane.prepare_toolchain, depends=("source", "runner"))
                    checks.intel_pty(lane)
                self.assertEqual(lane.rows["toolchain"]["classification"], expected)
                self.assertEqual(attempted, [lane.worktree, lane.source] if scenario == "prepared" else [])
                if scenario == "prepared":
                    proof = lane.rows["toolchain"]["evidence"]
                    self.assertEqual((proof["pin"], proof["rustupOrigin"]), (installed, "HOMEBREW_WRAPPED"))
                    self.assertEqual((lane.env["RUSTC"], lane.env["CARGO"], lane.env["RUSTC_WRAPPER"]),
                                     (str(tool_bin / "rustc"), str(tool_bin / "cargo"), ""))
                    self.assertNotIn("CARGO_BUILD_TARGET", lane.env)
                    self.assertEqual(lane.env["RUSTUP_DIST_SERVER"], d.DIST_SERVER)
                else:
                    self.assertEqual([lane.rows[key]["state"] for key in ("runtime-build", "runtime-baseline-build")],
                                     ["BLOCKED", "BLOCKED"])
                if scenario == "invalid":
                    self.assertEqual(calls, [])


class Coverage(unittest.TestCase):
    def test_setup_failure_has_complete_fixed_schema_without_environment_contents(self):
        for name, expected in d.RECEIPTS.items():
            lane = d.Lane(name, {"LOCAL_PRIVATE_FIXTURE": "private environment control"})
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(lane.execute(lambda _: None), 1)
            self.assertNotIn("private environment control", output.getvalue())
            records = [json.loads(line) for line in output.getvalue().splitlines()]
            self.assertEqual({row["step"] for row in records[:-1]}, set(expected))
            self.assertEqual(records[0]["classification"], "SETUP_REJECTED")
            self.assertEqual(records[-1]["counts"], {"PASS": 1, "FAIL": 1, "BLOCKED": len(expected) - 2})
            for record in records[:-1]:
                self.assertEqual(set(record), {"kind", "schemaVersion", "lane", "step", "state", "classification",
                                               "exit", "seconds", "processCleanup", "evidence"})

    def test_audit_runs_rustsec_production_and_inventory_after_full_npm_reports_findings(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        lane = d.Lane("audit", {})
        lane.source = lane.work = root
        lane.rows = {key: {"state": "PASS"} for key in d.COMMON}
        ok = ProcessObservation(0, 0.001, None, "PROCESS_GROUP_SUPERVISED")
        invoked = []

        def npm(step, _, args):
            invoked.append(step)
            production = "--omit=dev" in args
            counts = dict.fromkeys(("info", "low", "moderate", "high", "critical", "total"), 0)
            if not production:
                counts.update(high=1, total=1)
            return replace(ok, exit=0 if production else 1), json.dumps({"metadata": {"vulnerabilities": counts}}).encode()

        def command(argv, **_):
            if argv[0] == sys.executable:
                invoked.append("dependency-inventory")
                output = argv[-2]
                output.mkdir()
                (output / "sbom.cdx.json").write_text(json.dumps({"bomFormat": "CycloneDX", "specVersion": "1.6",
                                                                "components": [{"bom-ref": "fixture"}]}))
                (output / "license-review.json").write_text(json.dumps({"componentCount": 1, "missingLicenseText": []}))
                (output / "THIRD-PARTY-NOTICES.txt").touch()
                return ok, b""
            invoked.append("rustsec")
            self.assertEqual(argv[-1], lane.source / "Cargo.lock")
            return ok, b'{"vulnerabilities":{"count":0},"warnings":{}}'

        with patch.object(lane, "npm_bootstrap", return_value=(None, {})), \
                patch.object(lane, "npm_install", return_value=(ok, {})), \
                patch.object(lane, "npm_command", side_effect=npm), \
                patch.object(lane, "command", side_effect=command), \
                patch.object(lane, "check", side_effect=[b"", b"a" * 40]), \
                patch.object(lane, "cargo_command"), patch.object(checks, "digest", return_value="b" * 64), \
                contextlib.redirect_stdout(io.StringIO()):
            checks.dependency_audit(lane)
        self.assertEqual(invoked, ["npm-full", "npm-production", "rustsec", "dependency-inventory"])
        self.assertEqual((lane.rows["npm-full"]["state"], lane.rows["npm-full"]["exit"]), ("FAIL", 1))
        self.assertEqual([lane.rows[step]["state"] for step in invoked[1:]], ["PASS"] * 3)

    def test_creation_event_provenance_fails_before_git_on_wrong_event(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        event_path = root / "synthetic-push"
        head = "b" * 40
        event = {"created": True, "deleted": False, "ref": d.REF, "after": head}
        env = {"GITHUB_REPOSITORY": d.REPOSITORY, "GITHUB_REPOSITORY_ID": d.REPOSITORY_ID,
               "GITHUB_REF": d.REF, "GITHUB_EVENT_NAME": "push", "GITHUB_RUN_ATTEMPT": "1",
               "GITHUB_SHA": head, "GITHUB_EVENT_PATH": str(event_path)}
        for changes in ({"created": False}, {"deleted": True}, {"ref": "refs/heads/main"}, {"after": "c" * 40}, {}):
            event_path.write_text(json.dumps(event | changes))
            lane = d.Lane("intel", env if changes else env | {"GITHUB_RUN_ATTEMPT": "2"})
            with patch.object(lane, "command") as command, self.assertRaises(d.Rejected) as rejected:
                lane.verify_source(time.monotonic())
            self.assertEqual(rejected.exception.code, "TRIGGER_REJECTED")
            command.assert_not_called()

    def test_job_budgets_trigger_and_isolation(self):
        expected = {"windows": 12, "intel": 69, "audit": 30}
        self.assertEqual({lane: len(rows) for lane, rows in d.RECEIPTS.items()},
                         {"windows": 6, "intel": 21, "audit": 10})
        for lane, stages in d.RECEIPTS.items():
            self.assertLessEqual(sum(d.stage_budget(lane, step) for step in stages), d.TOTAL[lane] - 5)
            self.assertLess(d.TOTAL[lane] + 120, expected[lane] * 60)
        workflow = (d.ROOT / ".github/workflows/p14-d21.yml").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"^    runs-on: (\S+)$", workflow, re.M),
                         ["windows-2025", "macos-15-intel", "ubuntu-24.04"])
        self.assertEqual(re.findall(r"^    timeout-minutes: (\d+)$", workflow, re.M), ["12", "69", "30"])
        self.assertIn("branches: [codex/v2-p14-d21-diagnostics]", workflow)
        self.assertIn("permissions:\n  contents: read", workflow)
        self.assertEqual(workflow.count("github.repository_id == '1331414491' && github.event.created && github.run_attempt == 1"), 3)
        self.assertEqual(workflow.count("persist-credentials: false"), 3)
        self.assertEqual(workflow.count("package-manager-cache: false"), 1)
        self.assertNotRegex(workflow, r"upload-artifact|actions/cache|workflow_dispatch|pull_request")
        self.assertNotRegex(workflow, r"windows-embedded|cargo (test|build)")
        for value in re.findall(r"uses: ([^\n]+)", workflow):
            self.assertRegex(value, r"^actions/(checkout|setup-node|setup-python)@[a-f0-9]{40}$")

    def test_preserved_environment_filter_and_windows_key_normalization(self):
        with patch.dict(os.environ, {"rustc_Wrapper": "blocked", "GITHUB_TOKEN": "fixture", "ImAgEoS": "win25"}):
            env = tool_environment(dict(os.environ))
        self.assertNotIn("RUSTC_WRAPPER", {key.upper() for key in env})
        self.assertNotIn("GITHUB_TOKEN", {key.upper() for key in env})
        if os.name == "nt":
            self.assertEqual(env["IMAGEOS"], "win25")


if __name__ == "__main__":
    unittest.main()
