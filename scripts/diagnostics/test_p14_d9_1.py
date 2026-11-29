import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import p14_d9_1 as diagnostic
import d9_receipts as proof
from ci_capture import Captured
from ci_privacy import PrivacyError, encode
from ci_results import KEYBOARD_STAGES
from ci_rust import SETTINGS_TEST, SHUTDOWN_TEST


PRIVATE_TEXT = b"synthetic-private " + b"/home/" + b"synthetic-owner/worktree EXAMPLE_NEVER_PUBLISH"
SOURCE = SimpleNamespace(commit="a" * 40, version="2.0.0-rc.11")
DIGEST = "b" * 64
WINDOWS = {"GITHUB_JOB": "windows", "GITHUB_REF": diagnostic.REF, "GITHUB_RUN_ID": "2", "GITHUB_RUN_ATTEMPT": "1",
           "GITHUB_EVENT_NAME": "push", "GITHUB_REPOSITORY_ID": "1331414491", "GITHUB_SHA": SOURCE.commit}


def transcript(scope, observed, *, failed=False):
    name = scope[2].encode()
    mode = b"failures" if failed else b"successes"
    label = b"FAILED" if failed else b"ok"
    counts = b"0 passed; 1 failed" if failed else b"1 passed; 0 failed"
    return b"\n".join([b"running 1 test", b"test " + name + b" ... " + label,
                       mode + b":", b"---- " + name + b" stdout ----", PRIVATE_TEXT, *observed, mode + b":",
                       b"test result: " + label + b". " + counts + b"; 0 ignored; 0 measured; 6 filtered out; finished in 1.00s"])


def observations(fields):
    return [f"ASF_QA_DETAIL:{name}={value}".encode() for name, value in fields.items()]


def browser_record(mode):
    return {"tests": [{"name": name, "status": "PASS"} for name in proof.BROWSER_CASES[mode]], "status": "PASS",
            "browser": {"engine": "firefox", "version": "157.0"}, "browserTargetLoss": None, "playwrightVersion": "1.64.1",
            "journey": mode, "keyboardCheckpoints": sorted(KEYBOARD_STAGES), "cleanup": {"ownedServerExited": True},
            "screenshots": [], "binarySha256": DIGEST, "modelInvocations": 0, "remoteWrites": 0, "pageErrors": [],
            "fixture": PRIVATE_TEXT.decode()}


class Projections(unittest.TestCase):
    def test_exact_parented_memory_cases_project_only_proven_fields(self):
        for scope, facts, assertions in ((SETTINGS_TEST, proof.SOURCE_OBSERVATIONS, proof.SETTINGS_ASSERTIONS),
                                         (SHUTDOWN_TEST, proof.LIFECYCLE_OBSERVATIONS, proof.SHUTDOWN_ASSERTIONS)):
            value = proof.memory_case(transcript(scope, observations(facts)), scope, 0)
            self.assertEqual(value["observations"], facts)
            self.assertEqual(value["passedFrozenAssertions"], list(assertions))
            self.assertEqual(value["testId"], scope[2])
            self.assertNotIn(PRIVATE_TEXT, encode(value))

    def test_pass_token_alone_and_incomplete_lifecycle_never_pass(self):
        fields = observations(proof.LIFECYCLE_OBSERVATIONS)
        for actual in ([], fields[:-1], fields + [fields[0]], fields + [b"ASF_QA_DETAIL:credential=" + PRIVATE_TEXT]):
            with self.assertRaises(PrivacyError):
                proof.memory_case(transcript(SHUTDOWN_TEST, actual), SHUTDOWN_TEST, 0)

    def test_swapped_case_and_wrong_exit_are_refused(self):
        actual = transcript(SETTINGS_TEST, observations(proof.SOURCE_OBSERVATIONS))
        for scope, exit_code in ((SHUTDOWN_TEST, 0), (SETTINGS_TEST, 101), (SETTINGS_TEST, False), (("unknown", "unknown", "unsafe"), 0)):
            with self.assertRaises(PrivacyError):
                proof.memory_case(actual, scope, exit_code)

    def test_early_extraction_or_unconfirmed_cleanup_is_refused(self):
        for key, value in (("memory.ready.early_response", 1), ("memory.ready.cleanup_confirmed", 0), ("memory.extract.status", 400)):
            facts = {**proof.LIFECYCLE_OBSERVATIONS, key: value}
            with self.assertRaises(PrivacyError):
                proof.memory_case(transcript(SHUTDOWN_TEST, observations(facts)), SHUTDOWN_TEST, 0)

    def test_expected_child_failure_requires_both_real_checkpoints(self):
        raw = transcript(SETTINGS_TEST, sorted(proof.CHILD_FAILURE), failed=True)
        result = proof.memory_case(raw, SETTINGS_TEST, 101, child_failure=True)
        self.assertTrue(result["childFailurePropagated"])
        self.assertNotIn(PRIVATE_TEXT, encode(result))
        for incomplete in (raw.replace(next(iter(proof.CHILD_FAILURE)), b""), raw + b"\nASF_QA_DETAIL:x=1"):
            with self.assertRaises(PrivacyError):
                proof.memory_case(incomplete, SETTINGS_TEST, 101, child_failure=True)

    def test_source_screening_failure_projects_only_approved_categories(self):
        fields = {"memory.source.status": 400, "memory.source.code": "sensitive_memory_content",
                  "memory.source.screen_field": "metadata", "memory.source.screen_environment": 1}
        raw = transcript(SETTINGS_TEST, [*observations(fields), b"ASF_QA_CHECKPOINT:memory.settings.source_resolution"], failed=True)
        report = proof.memory_failure(raw, SETTINGS_TEST, 101)
        self.assertEqual(report["observations"], fields)
        self.assertEqual(report["checkpoints"], ["memory.settings.source_resolution"])
        self.assertNotIn(PRIVATE_TEXT, encode(report))
        with self.assertRaises(PrivacyError):
            proof.memory_failure(raw.replace(b"metadata", PRIVATE_TEXT), SETTINGS_TEST, 101)

    def test_python_staging_is_a_verified_subset_of_one_complete_contract_run(self):
        inventory = {proof.STAGING_PREFIX + f"test_case{i}" for i in range(16)} | {"base.Contract.test_receipt"}
        rows = [f"{name.rsplit('.', 1)[-1]} ({name}) ... ok".encode() for name in sorted(inventory)]
        actual = b"\n".join([PRIVATE_TEXT, *rows, b"Ran 17 tests in 1.000s\n\nOK\n"])
        value = proof.python_contracts(actual, inventory)
        self.assertEqual((value["tests"], value["stagingPassed"]), (17, 16))
        self.assertNotIn(PRIVATE_TEXT, encode(value))
        for bad in (actual.replace(rows[0], rows[1]), actual.replace(b" ... ok", b" ... skipped 'unused'", 1),
                    actual.replace(rows[0], b"test_case9 (base.A.test_unrelated) ... ok")):
            with self.assertRaises(PrivacyError):
                proof.python_contracts(bad, inventory)

    def test_launcher_counts_and_four_completion_records_are_required(self):
        raw = b"\n".join([b"ok " + str(i).encode() + b" - fixture" for i in range(1, 5)] +
                         [PRIVATE_TEXT, b"# tests 4\n# pass 4\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n"])
        self.assertEqual(proof.launcher_contracts(raw)["passed"], 4)
        self.assertNotIn(PRIVATE_TEXT, encode(proof.launcher_contracts(raw)))
        for bad in (raw.replace(b"ok 4", b"ok 3"), raw.replace(b"# skipped 0", b"# skipped 1"), raw + b"# pass 7\n"):
            with self.assertRaises(PrivacyError):
                proof.launcher_contracts(bad)

    def test_installed_identity_requires_catalog_pins_and_no_unrestricted_fields(self):
        verified = {"playwrightVersion": "1.64.1", "catalogBrowserVersion": "157.0", "firefoxRevision": "1555",
                    "installedExecutableMatched": True}
        self.assertEqual(proof.browser_identity(verified), verified)
        for change in ({"firefoxRevision": "1554"}, {"installedExecutableMatched": 1}, {"file": PRIVATE_TEXT.decode()}):
            with self.assertRaises(PrivacyError):
                proof.browser_identity({**verified, **change})

    def test_descriptor_proof_binds_the_binary_and_rejects_extra_values(self):
        expected = {"launchDescriptorVerified": True, "probeExit": 0, "binarySha256": DIGEST}
        self.assertEqual(proof.executable_proof(expected, {"sha256": DIGEST}), expected)
        for change in ({"binarySha256": "e" * 64}, {"probeExit": False}, {"command": PRIVATE_TEXT.decode()}):
            with self.assertRaises(PrivacyError):
                proof.executable_proof({**expected, **change}, {"sha256": DIGEST})

    def test_full_and_focused_journeys_require_complete_inventory_and_owned_cleanup(self):
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp) / "results.json"
            for mode, count in (("full", 11), ("keyboard", 3)):
                valid = browser_record(mode)
                file.write_bytes(encode(valid))
                actual = proof.journey(file, valid, mode, {"sha256": DIGEST}, 0)
                self.assertEqual(actual["passed"], count)
                self.assertTrue(actual["ownedServerExited"])
                self.assertNotIn(PRIVATE_TEXT, encode(actual))
                for change in ({"cleanup": {"ownedServerExited": False}}, {"tests": valid["tests"][1:]}, {"screenshots": ["raw"]},
                               {"binarySha256": "0" * 64}, {"pageErrors": [{"message": PRIVATE_TEXT.decode()}]},
                               {"tests": [{"name": "substituted", "status": "PASS"}, *valid["tests"][1:]]}):
                    result = {**valid, **change}
                    file.write_bytes(encode(result))
                    with self.assertRaises(PrivacyError):
                        proof.journey(file, result, mode, {"sha256": DIGEST}, 0)


class Reachability(unittest.TestCase):
    def setUp(self):
        owned = tempfile.TemporaryDirectory()
        self.addCleanup(owned.cleanup)
        self.path = Path(owned.name)
        self.identity = diagnostic.provenance(SOURCE, WINDOWS, "Windows")
        self.lane = diagnostic.Lane(SOURCE, self.identity, self.path)

    def test_scope_rejects_unknown_event_ref_platform_and_provenance(self):
        for alternate in ({"GITHUB_EVENT_NAME": "workflow_dispatch"}, {"GITHUB_REF": "refs/heads/main"}, {"GITHUB_JOB": "other"},
                          {"GITHUB_RUN_ID": PRIVATE_TEXT.decode()}, {"GITHUB_SHA": "b" * 40}, {"GITHUB_RUN_ATTEMPT": "2"}):
            with self.assertRaises(PrivacyError):
                diagnostic.provenance(SOURCE, {**WINDOWS, **alternate}, "Windows")
        with self.assertRaises(PrivacyError):
            diagnostic.provenance(SOURCE, WINDOWS, "Linux")

    def test_exact_checkout_provenance_enforces_parent_added_inventory_and_clean_tree(self):
        actual = [f"{SOURCE.commit} {diagnostic.PRODUCT}".encode(),
                  b"".join(b"A\0" + name.encode() + b"\0" for name in sorted(diagnostic.ADDED)), b""]
        with patch.object(diagnostic, "git", side_effect=actual):
            diagnostic.check_checkout(SOURCE)
        for offset, changed in ((0, SOURCE.commit.encode()), (1, actual[1] + b"M\0Cargo.lock\0"), (2, b"M workflow")):
            altered = actual[:]
            altered[offset] = changed
            with patch.object(diagnostic, "git", side_effect=altered), self.assertRaises(PrivacyError):
                diagnostic.check_checkout(SOURCE)

    def test_omitting_or_corrupting_each_predecessor_blocks_later_evidence(self):
        for job, plan in diagnostic.PLANS.items():
            identity = {**self.identity, "job": job}
            for step in plan[:-1]:
                (self.path / f"{step}.json").write_bytes(encode(diagnostic.passed(identity, step)))
            diagnostic.prior_steps(plan, plan[-1], self.path, identity)
            for step in plan[:-1]:
                file = self.path / f"{step}.json"
                original = file.read_bytes()
                file.unlink()
                with self.assertRaises(FileNotFoundError):
                    diagnostic.prior_steps(plan, plan[-1], self.path, identity)
                for change in ({"exit": False}, {"classification": "FAIL"}, {"identity": {**identity, "runId": 99}},
                               {"stdout": PRIVATE_TEXT.decode()}):
                    file.write_bytes(encode({**diagnostic.passed(identity, step), **change}))
                    with self.assertRaises(PrivacyError):
                        diagnostic.prior_steps(plan, plan[-1], self.path, identity)
                file.write_bytes(original)

    def test_windows_phase_invokes_both_originals_with_the_synthetic_parent_and_actual_failure_control(self):
        results = [(Captured(0, 1), transcript(SETTINGS_TEST, observations(proof.SOURCE_OBSERVATIONS))),
                   (Captured(0, 2), transcript(SHUTDOWN_TEST, observations(proof.LIFECYCLE_OBSERVATIONS))),
                   (Captured(101, 1), transcript(SETTINGS_TEST, sorted(proof.CHILD_FAILURE), failed=True))]
        with patch.object(diagnostic, "memory_executable", return_value=self.path / "built.exe"), \
             patch.object(self.lane, "command", side_effect=results) as called:
            outcome = self.lane.windows_lifecycle()
        self.assertEqual([call.args[1][1] for call in called.call_args_list], [SETTINGS_TEST[2], SHUTDOWN_TEST[2], SETTINGS_TEST[2]])
        self.assertTrue(all(call.kwargs["env"]["ASF_MEMORY_SYNTHETIC_PARENT_TOKEN"] == "repository adapters" for call in called.call_args_list))
        self.assertEqual(called.call_args_list[-1].kwargs["env"]["TEMP"], str(self.path / "invalid-temp-directory"))
        self.assertTrue(outcome["cases"][2]["childFailurePropagated"])

    def test_windows_prescribed_component_scope_has_both_threads_and_unsuppressed_memory_suite(self):
        commands = diagnostic.MODES["d9-memory"]
        self.assertEqual(commands[0], commands[1] + ["--", "--test-threads=1"])
        self.assertEqual(commands[1], ["cargo", "test", "--locked", "-p", "factory-api", "--test", "memory", "-j", "1"])
        self.assertEqual([command[command.index("-p") + 1] for command in commands[2:]],
                         ["factory-files", "factory-memory", "factory-agent", "factory-core", "factory-policy"])
        self.assertIn(diagnostic.SECURITY_CASE, diagnostic.declared_tests((diagnostic.ROOT / diagnostic.MEMORY_SOURCE).read_text("utf-8")))

    def test_memory_executable_requires_exact_checkout_artifact_and_source_bound_log(self):
        build = self.path / "target/debug/deps"
        build.mkdir(parents=True)
        binary = build / ("memory-" + "1" * 16 + ".exe")
        binary.write_bytes(b"synthetic-test-artifact")
        event = {"reason": "compiler-artifact", "executable": str(binary), "profile": {"test": True},
                 "target": {"kind": ["test"], "name": "memory", "src_path": str(self.path / diagnostic.MEMORY_SOURCE)}}
        raw = json.dumps(event).encode() + b"\n"
        source = {"sourceCommit": SOURCE.commit, "testId": "d9-memory", "result": "PASS", "sourceUnchanged": True,
                  "sourceFingerprint": "c" * 64, "commands": [{"argv": diagnostic.MODES["d9-memory"][0], "sha256": diagnostic.digest(raw)}]}
        output = self.path / "d9-memory-1.log"
        receipt = self.path / "d9-memory-results.json"
        output.write_bytes(raw)
        receipt.write_bytes(encode(source))
        with patch.object(diagnostic, "ROOT", self.path), patch.object(diagnostic, "tracked_fingerprint", return_value="c" * 64):
            self.assertEqual(diagnostic.memory_executable(self.path, SOURCE), binary)
            output.write_bytes(raw + PRIVATE_TEXT)
            with self.assertRaises(PrivacyError):
                diagnostic.memory_executable(self.path, SOURCE)
            raw = json.dumps({**event, "executable": str(self.path / "unrelated.exe")}).encode() + b"\n"
            output.write_bytes(raw)
            source["commands"][0]["sha256"] = diagnostic.digest(raw)
            receipt.write_bytes(encode(source))
            with self.assertRaises(PrivacyError):
                diagnostic.memory_executable(self.path, SOURCE)

    def test_build_and_python_mode_preserve_locked_recipe_and_discovery(self):
        self.assertEqual(diagnostic.MODES["build"], [["cargo", "build", "--release", "--locked", "--features", "embedded-dashboard", "-p", "factory-cli", "-j", "1"]])
        expected = ["python", "-B", "-m", "unittest", "discover", "-s", "scripts/v2_p14", "-p", "test_*.py"]
        self.assertIn(expected, diagnostic.MODES["contracts"])
        actual = diagnostic.checkout_contracts(diagnostic.ROOT, ("scripts/v2_p14", "test_*.py"))
        self.assertEqual(len(actual), 90)
        self.assertEqual(sum(name.startswith(proof.STAGING_PREFIX) for name in actual), 16)

    def test_build_checks_actual_locked_build_receipt(self):
        self.lane.build_record.write_bytes(b"private fixture receipt")
        with patch.object(self.lane, "qualification", return_value={"seconds": 77}) as run, \
             patch.object(diagnostic, "tracked_fingerprint", return_value="c" * 64), \
             patch.object(diagnostic, "read_receipt", return_value=(100, DIGEST)) as validate:
            result = self.lane.build()
        run.assert_called_once_with("build")
        validate.assert_called_once_with(self.lane.build_record, SOURCE.commit, "c" * 64, diagnostic.ROOT / "target/release/factory")
        self.assertEqual(result["binarySha256"], DIGEST)

    def test_stage_with_stable_hardlinked_cargo_source_runs_descriptor_probe(self):
        file = self.path / "staged/factory"
        identity = {"sha256": DIGEST, "bytes": 100, "dev": "1", "ino": "2"}
        staged = SimpleNamespace(path=file, identity=identity)
        self.lane.build_record.write_bytes(b"private receipt")
        source = SimpleNamespace(st_dev=1, st_ino=3, st_mode=0o100700, st_nlink=2, st_size=100, st_mtime_ns=5, st_ctime_ns=8)
        valid = {"launchDescriptorVerified": True, "probeExit": 0, "binarySha256": DIGEST}
        with patch.object(diagnostic, "source_file_stat", return_value=source), \
             patch.object(diagnostic, "tracked_fingerprint", return_value="c" * 64), \
             patch.object(diagnostic, "stage", return_value=staged) as exact_stage, \
             patch.object(self.lane, "command", return_value=(Captured(0, 2), encode(valid))) as probe:
            outcome = self.lane.stage()
        exact_stage.assert_called_once_with(diagnostic.ROOT, self.lane.build_record, SOURCE.commit, "c" * 64, file.parent)
        self.assertEqual(outcome["sourceLinkCount"], "multiple")
        self.assertTrue(outcome["launchDescriptorVerified"])
        self.assertEqual(probe.call_args.args[1], ["node", diagnostic.FIREFOX_HELPER, "probe"])
        self.assertEqual(json.loads(probe.call_args.kwargs["env"]["ASF_P13_BINARY_VERIFICATION"]), identity)

    def test_install_and_original_journeys_route_exact_entrypoints(self):
        identity = {"sha256": DIGEST, "bytes": 100, "dev": "1", "ino": "2"}
        diagnostic.write_receipt(self.path / "binary-identity.json", identity)
        verified = {"playwrightVersion": "1.64.1", "catalogBrowserVersion": "157.0", "firefoxRevision": "1555",
                    "installedExecutableMatched": True}
        with patch.object(self.lane, "qualification") as install, \
             patch.object(self.lane, "command", return_value=(Captured(0, 1), encode(verified))) as check:
            self.assertEqual(self.lane.firefox_install()["firefoxRevision"], "1555")
        install.assert_called_once_with("d9-firefox-install")
        self.assertEqual(check.call_args.args[1], ["node", diagnostic.FIREFOX_HELPER, "installed"])

        def browser(label, argv, timeout, *, env):
            self.assertEqual(argv, ["node", "scripts/v2_p13/browser.mjs"])
            self.assertEqual(json.loads(env["ASF_P13_BINARY_VERIFICATION"]), identity)
            mode = env["ASF_P13_JOURNEY"]
            output = Path(env["ASF_P13_OUTPUT"])
            output.mkdir()
            (output / "results.json").write_bytes(encode(browser_record(mode)))
            return Captured(0, 7), b""

        with patch.object(self.lane, "command", side_effect=browser):
            self.assertEqual(self.lane.firefox_full()["passed"], 11)
            self.assertEqual(self.lane.firefox_keyboard()["passed"], 3)

    def test_linux_launcher_calls_the_existing_node_suite(self):
        raw = b"\n".join([b"ok " + str(i).encode() + b" - fixture" for i in range(1, 5)] +
                         [b"# tests 4\n# pass 4\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n"])
        with patch.object(self.lane, "command", return_value=(Captured(0, 1), raw)) as run:
            self.assertEqual(self.lane.linux_launcher()["passed"], 4)
        self.assertEqual(run.call_args.args[1], ["node", "--test", "--test-reporter=tap", proof.LAUNCHER])

    def test_main_does_not_relay_subprocess_failures_or_run_a_step_with_missing_prerequisites(self):
        output = io.StringIO()
        env = {**WINDOWS, "RUNNER_TEMP": str(self.path)}
        with patch.dict(os.environ, env), patch.object(sys, "argv", ["runner", "windows-lifecycle"]), \
             patch.object(diagnostic, "source_identity", return_value=SOURCE), patch.object(diagnostic, "check_checkout"), \
             patch.object(diagnostic.platform, "system", return_value="Windows"), \
             patch.object(diagnostic.Lane, "windows_lifecycle", side_effect=RuntimeError(PRIVATE_TEXT.decode())) as run, \
             contextlib.redirect_stdout(output):
            self.assertEqual(diagnostic.main(), 1)
            run.assert_not_called()
            out = self.path / "asf-p14/private/d9-1"
            out.mkdir(parents=True)
            for step in diagnostic.PLANS["windows"][:-1]:
                diagnostic.write_receipt(out / f"{step}.json", diagnostic.passed(self.identity, step))
            self.assertEqual(diagnostic.main(), 1)
        run.assert_called_once_with()
        result = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([row["classification"] for row in result], ["INCOMPLETE_EVIDENCE"] * 2)
        self.assertTrue(all(row["identity"]["productSource"] == diagnostic.PRODUCT for row in result))
        self.assertNotIn(PRIVATE_TEXT.decode(), output.getvalue())

    def test_checkout_failure_captures_both_git_streams_and_publishes_generic_result(self):
        output, errors = io.StringIO(), io.StringIO()
        failure = subprocess.CalledProcessError(128, ["git"], output=PRIVATE_TEXT, stderr=PRIVATE_TEXT)
        with patch.dict(os.environ, WINDOWS), patch.object(sys, "argv", ["runner", "preflight"]), \
             patch.object(diagnostic.subprocess, "run", side_effect=failure) as git, \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            self.assertEqual(diagnostic.main(), 1)
        self.assertTrue(git.call_args.kwargs["capture_output"])
        self.assertEqual(errors.getvalue(), "")
        self.assertNotIn(PRIVATE_TEXT.decode(), output.getvalue())
        self.assertEqual(json.loads(output.getvalue())["classification"], "INCOMPLETE_EVIDENCE")


if __name__ == "__main__":
    unittest.main()
