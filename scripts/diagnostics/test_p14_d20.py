import contextlib
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import p14_d20 as d
import p14_d20_assets as assets
import p14_d20_checks as checks
from p14_d20_toolchain import ProcessObservation, run_owned, tool_environment
import run


def queue():
    return {"initial": [0, 0], "peak": [1000, 5], "enqueued": [1000, 5], "dequeued": [1000, 5],
            "first_dequeue_us": 10, "last_dequeue_us": 300, "arrivals": [5, 0, 0, 0], "notifies": 6,
            "waits": 2, "wakes": 2, "max_wait_us": 40, "close_code": 2, "overflow": None}


class Coverage(unittest.TestCase):
    def test_windows_dictionary_boundary(self):
        windows_root = Path(os.environ["SystemRoot"]) if os.name == "nt" else Path(tempfile.gettempdir())
        env = {"IMAGEOS": "windows-2025-vs2026", "IMAGEVERSION": "20261129.326.1", "SYSTEMROOT": str(windows_root)}
        with patch.object(d, "canonical") as canonical:
            row = d.windows_identity(env, "ServerDatacenter", "26100", 33828)
        canonical.assert_called_once_with(windows_root, directory=True)
        self.assertEqual(row["build"], "26100.33828")
        for field in env:
            with self.subTest(field=field):
                with self.assertRaises(d.Rejected):
                    d.windows_identity({key: value for key, value in env.items() if key != field},
                                       "ServerDatacenter", "26100", 33828)

    @unittest.skipUnless(os.name == "nt", "Windows Python required")
    def test_actual_windows_environment_mapping(self):
        variable_name = "ASf_D20_DictProbe"
        with patch.dict(os.environ, {variable_name: "synthetic"}):
            self.assertIn(variable_name, os.environ)
            self.assertNotIn(variable_name, dict(os.environ))
            self.assertIn(variable_name.upper(), dict(os.environ))
        self.assertNotIn(variable_name, os.environ)

    def test_credentials_and_selection_overrides_are_filtered(self):
        keys = ("ruStc", "CARGO_BUILD_TARGET", "Rustc_Workspace_Wrapper", "gItHub_EnV",
                "GH_TOKEN", "node_auth_token", "Rustup_Dist_Server")
        parent = dict.fromkeys(keys, "synthetic") | {"PATH": "fixture"}
        self.assertEqual(tool_environment(parent), {"PATH": "fixture"})

    def test_release_recipe_equivalence_to_integrated(self):
        root = Path.cwd()
        rust = root / "rust"
        cargo = root / "cargo"
        commit = "b" * 40
        environment = {"ASF_P14_PUBLIC_CI": "1", "CARGO_HOME": str(cargo)}
        expected = ["cargo", "test", "--release", "--locked", "-p", "factory-api", "--features",
                    "embedded-dashboard", "-j", "1", "--", "--test-threads=1"]
        self.assertEqual(checks.MODES["embedded-tests"], [expected])
        self.assertEqual(checks.MODES["build"], [["cargo", "build", "--release", "--locked", "--features",
                                                "embedded-dashboard", "-p", "factory-cli", "-j", "1"]])
        with patch.object(run, "ROOT", root), patch.object(run.subprocess, "check_output",
                  side_effect=[str(rust), f"commit-hash: {commit}\nhost: x86_64-pc-windows-msvc\n"]):
            reference = run.release_environment(environment, "1796400000")
        self.assertEqual(checks.windows_release_env(environment, root, rust, commit, "1796400000"), reference)

    def test_commands_use_compilers_accepted_by_the_toolchain_and_current_identity(self):
        lane = d.Lane("windows", {})
        lane.cargo = Path("pinned-cargo")
        lane.rustc = Path("pinned-rustc")
        lane.env.update(RUSTC=str(lane.rustc), CARGO=str(lane.cargo), RUSTC_WRAPPER="", RUSTC_WORKSPACE_WRAPPER="")
        lane.compiler_sha256 = {"rustc": "actual-rust", "cargo": "actual-cargo"}
        with patch.object(d, "digest", side_effect=["actual-rust", "actual-cargo"] * 2):
            for recipe in ("build", "embedded-tests"):
                self.assertEqual(lane.cargo_command(checks.MODES[recipe][0]),
                                 [lane.cargo, *checks.MODES[recipe][0][1:]])
        lane.env["RUSTC_WRAPPER"] = "invalid"
        with self.assertRaises(d.Rejected):
            lane.cargo_command(checks.MODES["build"][0])

    def test_pty_receipts_require_fixed_fields_and_reconcile_queue_limit(self):
        slow = queue() | {"overflow": [2, 1024, 256, 200, 2000], "close_code": 1}
        row = {"healthy": queue(), "slow": slow, "persisted_success": True, "burst_bytes": 280 * 8192,
               "terminal_released": True, "fixture_removed": True,
               "resume": True, "alive": True}
        raw = lambda value: checks.PTY_PREFIX + json.dumps(value).encode()
        self.assertEqual(checks.pty_observation(raw(row)), row)
        for mutation in (row | {"private_path": "private"}, row | {"burst_bytes": -1},
                         row | {"slow": slow | {"overflow": [1, 1024, 256, 200, 2000]}}):
            with self.subTest(malformed=True), self.assertRaises(d.Rejected):
                checks.pty_observation(raw(mutation))
        self.assertIsNone(checks.pty_observation(b"unrestricted text"))

    def test_actual_discovery_format_excludes_summary_and_rejects_bad_names(self):
        self.assertEqual(checks.names_from_test_list(b"tests::case: test\n\n1 test, 0 benchmarks\n"), ["tests::case"])
        with self.assertRaises(d.Rejected):
            checks.names_from_test_list(b"fixture path: test\n")

    def test_release_summary_requires_each_executable_and_doctests(self):
        lane = d.Lane("windows", {})
        exe = (lane.source / "target/release/deps/factory_api-ea3f382d34ca792a.exe").resolve()
        binary = {("factory_api", "lib"): exe}
        text = f"Running unittests src/lib.rs ({exe})\n".encode()
        summary = b"test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s\n"
        results, docs = checks.executed_release_suites(text + summary + b"\nDoc-tests factory_api\n" + summary, lane, binary)
        self.assertEqual(results[("factory_api", "lib")]["passed"], 1)
        self.assertEqual(docs["passed"], 1)
        with self.assertRaises(d.Rejected):
            checks.executed_release_suites(text + summary, lane, binary)

    def test_windows_scheduler_reaches_release_only_after_preparation_and_production(self):
        lane = d.Lane("windows", {})
        called = []

        def capture_stage(step, operation, *, depends=()):
            if all(lane.rows.get(key) == "PASS" for key in depends):
                called.append(step)
                lane.rows[step] = "PASS"
            else:
                lane.rows[step] = "BLOCKED"

        for fail in ("source", "runner", "toolchain", ""):
            called.clear()
            lane.rows = {key: "FAIL" if key == fail else "PASS" for key in d.COMMON}
            with patch.object(lane, "step", capture_stage):
                checks.windows_release(lane)
            self.assertEqual("production-build" in called, not fail)
            self.assertEqual("embedded-run" in called, not fail)

    def test_dependency_audit_runs_rustsec_after_npm_failure(self):
        lane = d.Lane("audit", {})
        lane.rows = {key: "PASS" for key in d.COMMON}
        invoked = []

        def capture_stage(step, operation, *, depends=()):
            if all(lane.rows.get(key) == "PASS" for key in depends):
                invoked.append(step)
                lane.rows[step] = "FAIL" if step == "npm-full" else "PASS"
            else:
                lane.rows[step] = "BLOCKED"

        with patch.object(lane, "step", capture_stage):
            checks.dependency_audit(lane)
        self.assertIn("npm-production", invoked)
        self.assertIn("rustsec", invoked)
        self.assertIn("dependency-inventory", invoked)

    def test_each_lane_reconciles_every_receipt_after_setup_failure(self):
        for name, expected in d.RECEIPTS.items():
            lane = d.Lane(name, {})
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(lane.execute(lambda _: None), 1)
            records = [json.loads(line) for line in output.getvalue().splitlines()]
            self.assertEqual({row["step"] for row in records[:-1]}, set(expected))
            self.assertEqual(records[0]["classification"], "SETUP_REJECTED")
            self.assertEqual(records[-1]["counts"]["BLOCKED"], len(expected) - 2)

    def test_budget_and_trigger_contract(self):
        expected = {"windows": 180, "intel": 69, "audit": 30}
        for lane, stages in d.RECEIPTS.items():
            self.assertLessEqual(sum(d.stage_budget(lane, step) for step in stages), d.TOTAL[lane])
            self.assertLess(d.TOTAL[lane] + 120, expected[lane] * 60)
        workflow = (d.ROOT / ".github/workflows/p14-d20.yml").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"^    runs-on: (\S+)$", workflow, re.M),
                         ["windows-2025", "macos-15-intel", "ubuntu-24.04"])
        self.assertEqual(re.findall(r"^    timeout-minutes: (\d+)$", workflow, re.M), ["180", "69", "30"])
        self.assertEqual(workflow.count("github.repository_id == '1331414491' && github.event.created && github.run_attempt == 1"), 3)
        self.assertEqual(workflow.count("persist-credentials: false"), 3)
        self.assertEqual(workflow.count("package-manager-cache: false"), 2)
        self.assertNotRegex(workflow, r"upload-artifact|actions/cache|workflow_dispatch|pull_request")
        for value in re.findall(r"uses: ([^\n]+)", workflow):
            self.assertRegex(value, r"^actions/(checkout|setup-node|setup-python)@[a-f0-9]{40}$")

    @unittest.skipUnless(os.name == "nt", "Windows process supervision required")
    def test_resource_stop_reaps_owned_tree_before_receipt(self):
        with tempfile.TemporaryDirectory() as folder:
            parent = Path(folder)
            # Let the real parent create a descendant before the resource stop.
            spawned = parent / "spawned"
            command = (
                "import pathlib,subprocess,sys,time;"
                "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)']);"
                "pathlib.Path(sys.argv[1]).write_text(str(child.pid));time.sleep(20)"
            )
            result, raw = run_owned([sys.executable, "-B", "-c", command, spawned], cwd=parent,
                                    environment=os.environ, timeout=8, progress=lambda _: not spawned.is_file())
            self.assertEqual((result.exit, result.problem, result.cleanup), (None, "RESOURCE_LIMIT", "TREE_REAPED"))
            self.assertTrue(spawned.is_file())
            self.assertEqual(raw, b"")


class AssetCoverage(unittest.TestCase):
    def setUp(self):
        area = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = area / "source"
        self.output = self.source / assets.OUTPUT
        self.reference = area / "reviewed.json"
        self.entries = []
        self.files = {}
        for index in range(68):
            name = f"assets/chunk-{index:02}.js"
            body = f"console.log({index});\n".encode()
            self.entries.append({"path": name, "bytes": len(body), "sha256": sha256(body).hexdigest()})
            self.files[name] = body
        self.manifest = {
            "schemaVersion": 1, "sourceCommit": d.CANDIDATE, "npmLockSha256": d.CANDIDATE_NPM_LOCK_SHA256,
            "provenance": "R20_LOCKED_FRONTEND_BUILD_MATCHED_Q9_LINUX", "assets": self.entries,
        }
        self.enterContext(patch.object(assets, "REFERENCE", self.reference))
        self.enterContext(patch.object(assets, "REFERENCE_SHA256", ""))
        self.write_reference()

    def write_reference(self, raw=None):
        raw = json.dumps(self.manifest).encode("ascii") if raw is None else raw
        self.reference.write_bytes(raw)
        assets.REFERENCE_SHA256 = sha256(raw).hexdigest()

    def build_output(self):
        for name, body in self.files.items():
            path = self.output / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)

    def verify(self, output=None, source=d.CANDIDATE):
        return assets.verify_assets(self.source, self.output if output is None else output, source)

    def test_all_68_names_sizes_and_hashes_match(self):
        self.build_output()
        proof = self.verify()
        self.assertEqual((proof["expectedCount"], proof["observedCount"], proof["matchedCount"]), (68, 68, 68))
        self.assertEqual(proof["verdict"], "PASS")
        self.assertEqual(proof["comparisons"], ["MATCH"] * 68)
        expected = json.dumps(self.entries, separators=(",", ":"), sort_keys=True).encode("ascii")
        self.assertEqual(proof["observedManifestSha256"], sha256(expected).hexdigest())

    def test_missing_unexpected_and_same_count_inventory_are_rejected(self):
        self.build_output()
        first = self.output / self.entries[0]["path"]
        stranger = self.output / "arbitrary-private-name"
        for case, (missing, unexpected) in enumerate(((1, 0), (0, 1), (1, 1))):
            with self.subTest(case=case):
                first.unlink(missing_ok=True)
                stranger.unlink(missing_ok=True)
                if not missing:
                    first.write_bytes(self.files[self.entries[0]["path"]])
                if unexpected:
                    stranger.write_bytes(b"synthetic")
                with self.assertRaises(d.Rejected) as rejected:
                    self.verify()
                error = rejected.exception
                self.assertEqual(error.code, "ASSET_INVENTORY_MISMATCH")
                self.assertEqual((error.evidence["missingCount"], error.evidence["unexpectedCount"]), (missing, unexpected))
                self.assertEqual(error.evidence["observedCount"], 68 - missing + unexpected)
                self.assertNotIn(stranger.name, json.dumps(error.evidence))

    def test_equal_size_corruption_records_a_digest_mismatch(self):
        self.build_output()
        path = self.output / self.entries[13]["path"]
        path.write_bytes(b"x" * self.entries[13]["bytes"])
        with self.assertRaises(d.Rejected) as rejected:
            self.verify()
        self.assertEqual(rejected.exception.code, "ASSET_CONTENT_MISMATCH")
        proof = rejected.exception.evidence
        self.assertEqual((proof["digestMismatchCount"], proof["sizeMismatchCount"], proof["matchedCount"]), (1, 0, 67))
        self.assertEqual(proof["comparisons"][13], "DIGEST")

    def test_duplicate_invalid_and_unpinned_reference_rejected(self):
        self.build_output()
        first = self.entries[0]
        for name in (self.entries[1]["path"].upper(), "../outside.js", "assets/aux.js", "C:/sample.js"):
            with self.subTest(name=name):
                self.entries[0] = first | {"path": name}
                self.write_reference()
                with self.assertRaisesRegex(d.Rejected, "ASSET_REFERENCE_REJECTED"):
                    self.verify()
        self.entries[0] = first
        raw = json.dumps(self.manifest).encode("ascii").replace(b'"schemaVersion": 1', b'"schemaVersion": 1, "schemaVersion": 1')
        self.write_reference(raw)
        with self.assertRaisesRegex(d.Rejected, "ASSET_REFERENCE_REJECTED"):
            self.verify()
        self.reference.write_bytes(b"{}")
        with self.assertRaisesRegex(d.Rejected, "ASSET_REFERENCE_IDENTITY_REJECTED"):
            self.verify()

    def test_link_is_rejected_without_reading_linked_bytes(self):
        self.build_output()
        path = self.output / self.entries[0]["path"]
        linked = self.reference.with_name("owned-link-target")
        path.replace(linked)
        # A hard link is also outside the single-owned-file policy, and can be
        # created in a Windows fixture without elevation or symlink privileges.
        os.link(linked, path)
        with self.assertRaisesRegex(d.Rejected, "ASSET_OUTPUT_UNSAFE"):
            self.verify()

    def test_wrong_source_and_wrong_output_are_rejected(self):
        self.build_output()
        with self.assertRaisesRegex(d.Rejected, "ASSET_REFERENCE_SOURCE_REJECTED"):
            self.verify(source=d.R17)
        with self.assertRaisesRegex(d.Rejected, "ASSET_OUTPUT_ASSOCIATION_REJECTED"):
            self.verify(output=self.reference.parent)

    def release_fixture(self, case):
        lane = d.Lane("windows", {})
        lane.work = self.source.parent
        lane.source = lane.worktree = self.source
        lane.source.mkdir(exist_ok=True)
        lane.env.update(CARGO_HOME=str(lane.work / "cargo"), CARGO_TARGET_DIR=str(lane.source / "target"))
        lane.rustc = lane.work / "toolchain/bin/rustc.exe"
        lane.rustc.parent.mkdir(parents=True, exist_ok=True)
        lane.compiler_sha256 = {"rustc": "compiler-fixture"}
        observed_environment = {"rustcCommit": "d" * 40}
        lane.rows = {key: {"state": "PASS"} for key in d.COMMON}
        lane.rows["toolchain"]["evidence"] = observed_environment
        lane.rows["source"]["evidence"] = {"executedSource": d.CANDIDATE, "candidateTree": "d" * 40}
        status = ProcessObservation(0, 0.1, None, "TREE_REAPED")
        invoked = []

        def frontend(step, _, argv):
            self.assertEqual((step, argv), ("frontend-build", ["run", "build"]))
            self.build_output()
            if case == "comparison":
                (self.output / self.entries[0]["path"]).write_bytes(b"stale")
            return status, b""

        def cargo(argv, **kwargs):
            invoked.append(argv[1])
            if case == "changed-after-build":
                (self.output / self.entries[0]["path"]).write_bytes(b"replaced")
            if argv[1] == "build":
                binary = lane.source / "target/release/factory.exe"
                binary.parent.mkdir(parents=True)
                binary.write_bytes(b"disposable executable")
            return status, b""

        report = Mock(build_complete=True, build_seconds=0.1)
        report.fields.return_value = {"phase": "completed"}
        with (
            patch.object(lane, "verify_checkout") as checkout,
            patch.object(lane, "npm_bootstrap", return_value=(None, {})),
            patch.object(lane, "npm_install", return_value=(None, {})),
            patch.object(lane, "npm_command", side_effect=frontend) as npm,
            patch.object(lane, "check", side_effect=[str(lane.rustc.parent.parent).encode(), b"1796400000"]),
            patch.object(lane, "cargo_command", side_effect=lambda command: command),
            patch.object(lane, "command", side_effect=cargo),
            patch.object(checks, "rust_metadata", return_value=({}, {("factory_api", "lib")})),
            patch.object(checks, "sample", return_value={"availableDiskBytes": 10 << 30, "commitHeadroomBytes": 2 << 30}),
            patch.object(checks, "digest", side_effect=lambda path, _: d.digest(path)),
            patch.object(checks, "CargoDiagnostics") as diagnostic,
            patch.object(checks, "release_api_library", return_value=[{"fresh": True, "filenames": []}]),
            patch.object(checks, "cargo_artifacts", return_value={}),
            patch.object(checks, "executed_release_suites", return_value=({"lib": {"passed": 1, "failed": 0}}, {"failed": 0})),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            diagnostic.return_value.accept.return_value = report
            checks.windows_release(lane)
        self.assertTrue(all(call.args[:3] == (self.source, d.CANDIDATE, "d" * 40) for call in checkout.call_args_list))
        return lane.rows, invoked, npm.call_count

    def test_verified_fresh_build_output_binds_both_compilation_stages(self):
        rows, commands, npm_calls = self.release_fixture("valid")
        self.assertEqual((commands, npm_calls), (["build", "test"], 1))
        manifest = rows["frontend-build"]["evidence"]["observedManifestSha256"]
        for step in ("production-build", "embedded-run"):
            self.assertEqual(rows[step]["state"], "PASS")
            proof = rows[step]["evidence"]
            self.assertEqual(proof["frontendAssets"]["observedManifestSha256"], manifest)
            self.assertTrue(proof["frontendAssetsReverified"])

    def test_bad_frontend_blocks_both_builds_and_preserves_actual_npm_exit(self):
        rows, commands, npm_calls = self.release_fixture("comparison")
        self.assertEqual((commands, npm_calls), ([], 1))
        self.assertEqual((rows["frontend-build"]["classification"], rows["frontend-build"]["exit"]), ("ASSET_CONTENT_MISMATCH", 0))
        self.assertEqual([rows[step]["state"] for step in ("production-build", "embedded-run")], ["BLOCKED", "BLOCKED"])

    def test_stale_output_stops_before_frontend_command(self):
        self.build_output()
        rows, commands, npm_calls = self.release_fixture("stale")
        self.assertEqual((commands, npm_calls), ([], 0))
        self.assertEqual(rows["frontend-build"]["classification"], "ASSET_OUTPUT_STALE")

    def test_asset_change_during_production_blocks_embedded_stage(self):
        rows, commands, _ = self.release_fixture("changed-after-build")
        self.assertEqual(commands, ["build"])
        self.assertEqual(rows["production-build"]["classification"], "ASSET_CONTENT_MISMATCH")
        self.assertEqual(rows["embedded-run"]["state"], "BLOCKED")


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
                    head = d.R17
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


if __name__ == "__main__":
    unittest.main()
