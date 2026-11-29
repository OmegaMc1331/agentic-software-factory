"""Preflight contracts for execution, source identities and safe receipts."""

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import p14_d11 as d


def transcript(name, payload, state="ok"):
    passed, failed = (1, 0) if state == "ok" else (0, 1)
    suite_result = "ok" if passed else "FAILED"
    section = "successes" if passed else "failures"
    return (f"running 1 test\ntest {name} ... {state}\n{section}:\n---- {name} stdout ----\n"
            f"{payload}\n{section}:\ntest result: {suite_result}. {passed} passed; {failed} failed; 0 ignored; "
            "0 measured; 0 filtered out; finished in 1.25s\n").encode()


def ps_fields():
    return {"ide.ps." + name: 1 for name in d.POWERSHELL_SUCCESS | {"parent_sentinel"}} | {
        "ide.ps.startup_ms": 52, "ide.ps.command_ms": 80, "ide.ps.cleanup_ms": 75,
        "ide.ps.cursor_queries": 3, "ide.ps.cursor_responses": 3,
    }


def isolation_fields():
    return {"isolation." + name: 1 for name in d.ISOLATION_SUCCESS} | {
        "isolation." + name: value for name, value in d.ISOLATION_STATUSES.items()
    } | {"isolation.runs": 2, "isolation.delivery_a_denied": 403, "isolation.delivery_b_denied": 403}


def diagnostics(values):
    return "\n".join(f"ASF_QA_DETAIL:{key}={value}" for key, value in values.items())


def make_row(step, evidence, state="PASS"):
    return {"step": step, "state": state, "classification": state, "exit": 0 if state == "PASS" else 101,
            "seconds": 1, "evidence": evidence}


class Simulation:
    """Record the actual driver schedule without starting native tools."""

    def __init__(self, *, failed=None):
        self.failed = failed
        self.target_dir = d.ROOT / "target"
        self.target = d.TARGETS["intel"]
        self.env = {}
        self.calls = []

    def setup(self, step, command, _):
        self.calls.append((step, command))
        return make_row(step, {"completed": True}, "FAIL" if step == self.failed else "PASS")

    def run(self, step, argv, ceiling, _, **kwargs):
        self.calls.append((step, argv, ceiling, kwargs))
        return make_row(step, {}, "FAIL" if step == self.failed else "PASS")

    def build(self, step, suites, ceiling, **kwargs):
        self.calls.append((step, suites, ceiling, kwargs))
        executables = {} if step == self.failed else {suite: "fixture-executable" for suite in suites}
        return make_row(step, {}, "FAIL" if step == self.failed else "PASS"), executables

    def case(self, step, suite, exe, *, selector, serial, contention, inherited_git):
        self.calls.append((step, suite, exe, selector, serial, contention, inherited_git))
        return make_row(step, {}, "BLOCKED" if exe is None else "FAIL" if step == self.failed else "PASS")


def simulation_release():
    env = {"SOURCE_DATE_EPOCH": "1800000000", "CARGO_PROFILE_RELEASE_LTO": "true", "ASF_P14_PUBLIC_CI": "1",
           "CARGO_ENCODED_RUSTFLAGS": "\x1f".join((f"--remap-path-prefix={d.ROOT}=/asf/source",
                                                "--remap-path-prefix=/fixture/toolchain=/asf/toolchain",
                                                "--remap-path-prefix=/fixture/cargo=/asf/cargo"))}
    return env


class PlanContracts(unittest.TestCase):
    def test_windows_mandatory_cases_are_independently_reachable_after_test_failure(self):
        lane = Simulation(failed="services-serial")
        rows = d.windows(lane)
        self.assertEqual([row["step"] for row in rows], list(d.required_steps("windows")[1:]))
        self.assertFalse(d.aggregate("windows", [make_row("native-host", {"completed": True}), *rows]))
        self.assertEqual(rows[1]["state"], "FAIL")
        powershell = [call for call in lane.calls if call[0].startswith("powershell-")]
        self.assertEqual(len(powershell), 12)
        self.assertTrue(all(call[3] == d.POWERSHELL_TEST[2] for call in powershell))
        self.assertEqual(sum(call[5] for call in powershell), 6)
        self.assertIn(("cmd", d.SERVICES, "fixture-executable", d.CMD, False, False, False), lane.calls)
        self.assertTrue(any(call[0] == "cursor-fragments" and call[1] == d.STREAM for call in lane.calls))
        self.assertEqual([call[3] for call in lane.calls if call[0] in ("supervision-1", "supervision-2")],
                         list(d.OWNED_TREE))
        self.assertTrue(all(row["state"] == "PASS" for row in rows if row["step"] != "services-serial"))

    def test_windows_failed_build_only_blocks_its_executable_consumers(self):
        lane = Simulation(failed="services-build")
        rows = d.windows(lane)
        by_name = {row["step"]: row["state"] for row in rows}
        self.assertEqual(by_name["services-build"], "FAIL")
        self.assertEqual(by_name["powershell-01-fresh"], "BLOCKED")
        self.assertEqual(by_name["cursor-fragments"], "PASS")
        self.assertEqual(by_name["supervision-2"], "PASS")

    def test_intel_preserves_the_103_case_release_prefix_and_both_multi_project_modes(self):
        lane = Simulation(failed="prefix-files")
        with patch.object(d, "git", return_value=b"1800000000\n"), \
                patch.object(d, "release_environment", return_value=simulation_release()):
            rows = d.intel(lane)
        self.assertEqual([row["step"] for row in rows], list(d.required_steps("intel")[1:]))
        compiled, = (call for call in lane.calls if call[0] == "embedded-build")
        self.assertEqual(compiled[1:3], ((*d.PREFIX, d.MULTI), 9000))
        self.assertTrue(compiled[3]["release"])
        self.assertEqual(sum(len(d.source_tests(suite, True)) for suite in d.PREFIX), 103)
        self.assertEqual(len(d.source_tests(d.MULTI, True)), 15)
        self.assertIn(("multi-serial", d.MULTI, "fixture-executable", None, True, False, False), lane.calls)
        self.assertIn(("multi-normal", d.MULTI, "fixture-executable", None, False, False, False), lane.calls)
        self.assertIn(("multi-inherited-origin", d.MULTI, "fixture-executable", d.ISOLATION_TEST[2], False, False, True),
                      lane.calls)
        isolated = [call for call in lane.calls if call[0].startswith("multi-isolated-")]
        self.assertEqual(len(isolated), 5)
        self.assertTrue(all(call[3] == d.ISOLATION_TEST[2] for call in isolated))
        self.assertFalse(d.aggregate("intel", [make_row("native-host", {"completed": True}), *rows]))

    def test_setup_failure_blocks_intel_build_and_replays(self):
        lane = Simulation(failed="npm-ci")
        self.assertEqual([row["step"] for row in d.intel(lane)], ["install-npm", "npm-ci"])

    def test_intel_rejects_debug_missing_features_missing_target_and_wrong_release_inputs(self):
        argv = d.build_recipe((*d.PREFIX, d.MULTI), True)
        env = simulation_release()
        epoch = env["SOURCE_DATE_EPOCH"]
        self.assertTrue(d.verify_intel_recipe(argv, env, epoch)["lto"])
        for variant, values in (
            (d.build_recipe((*d.PREFIX, d.MULTI), False), env),
            ([token for token in argv if token != "embedded-dashboard"], env),
            (d.build_recipe(d.PREFIX, True), env),
            (argv, {**env, "CARGO_PROFILE_RELEASE_LTO": "false"}),
            (argv, {**env, "SOURCE_DATE_EPOCH": "1800000001"}),
            (argv, {**env, "CARGO_ENCODED_RUSTFLAGS": "--fixture"}),
        ):
            with self.subTest(variant=variant != argv), self.assertRaises(d.PrivacyError):
                d.verify_intel_recipe(variant, values, epoch)

    def test_release_resolver_output_is_private_and_malformed_output_fails(self):
        from ci_capture import Captured
        with TemporaryDirectory() as private:
            lane = d.Lane(Path(private), {"target": d.TARGETS["intel"], "lane": "intel", "diagnosticSource": "2" * 40})

            def resolver(argv, log, **options):
                self.assertEqual(argv[:3], [sys.executable, "-B", "-c"])
                self.assertEqual(options["limit"], 65_536)
                log.write_bytes(b"fixture-only compiler message")
                return Captured(0, 1)

            with patch.object(d, "capture", side_effect=resolver), self.assertRaises(ValueError), patch.object(lane, "emit") as emit:
                d.release_environment(lane, "1800000000")
            emit.assert_not_called()

    def test_invalid_provenance_prevents_construction_of_a_native_lane(self):
        with patch.object(sys, "argv", ["p14_d11.py", "windows"]), \
                patch.object(d, "checkout", side_effect=d.PrivacyError("Invalid")), patch.object(d, "Lane") as lane:
            with self.assertRaises(d.PrivacyError):
                d.main()
            lane.assert_not_called()

    def test_creation_event_ref_attempt_source_and_repository_are_bound(self):
        head = "2" * 40
        env = {"GITHUB_REPOSITORY_ID": d.REPOSITORY_ID, "GITHUB_EVENT_NAME": "push", "GITHUB_REF": d.REF,
               "GITHUB_SHA": head, "GITHUB_JOB": "intel", "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
               "GITHUB_WORKFLOW_REF": f"OmegaMc1331/agentic-software-factory/{d.WORKFLOW}@{d.REF}"}
        event = {"created": True, "forced": False, "deleted": False, "ref": d.REF, "after": head,
                 "before": "0" * 40, "repository": {"id": int(d.REPOSITORY_ID)}}
        self.assertEqual(d.verify_event("intel", head, env, event)["diagnosticSource"], head)
        for change in ({"GITHUB_EVENT_NAME": "workflow_dispatch"}, {"GITHUB_RUN_ATTEMPT": "2"},
                       {"GITHUB_REF": "refs/heads/main"}, {"GITHUB_SHA": "3" * 40},
                       {"GITHUB_REPOSITORY_ID": "1"}, {"GITHUB_JOB": "windows"}):
            with self.subTest(change=change), self.assertRaises(d.PrivacyError):
                d.verify_event("intel", head, {**env, **change}, event)
        for change in ({"created": False}, {"forced": True}, {"deleted": True}, {"after": env["GITHUB_REF"]}):
            with self.subTest(change=change), self.assertRaises(d.PrivacyError):
                d.verify_event("intel", head, env, {**event, **change})


class ReceiptContracts(unittest.TestCase):
    def test_successful_receipts_require_actual_scoped_observations(self):
        for suite, case, fields, key in (
            (d.SERVICES, d.POWERSHELL_TEST[2], ps_fields(), "ide.ps.cleanup"),
            (d.MULTI, d.ISOLATION_TEST[2], isolation_fields(), "isolation.deleted_status"),
        ):
            expected = {case}
            raw = transcript(case, diagnostics(fields))
            outcome = d.libtest_result(raw, suite, expected, 0)
            self.assertTrue(d.assertions_pass(suite, outcome, expected, set()))
            del fields[key]
            outcome = d.libtest_result(transcript(case, diagnostics(fields)), suite, expected, 0)
            self.assertFalse(d.assertions_pass(suite, outcome, expected, set()))
            outcome = d.libtest_result(transcript(case, ""), suite, expected, 0)
            self.assertFalse(d.assertions_pass(suite, outcome, expected, set()))

    def test_valid_failure_checkpoint_is_bound_to_test_and_suite(self):
        name = d.POWERSHELL_TEST[2]
        raw = transcript(name, "private runtime detail\nASF_QA_CHECKPOINT:ide.ps.completion", "FAILED")
        result = d.libtest_result(raw, d.SERVICES, {name}, 101)
        self.assertEqual(result["cases"][name]["checkpoints"], ["ide.ps.completion"])
        self.assertNotIn("private runtime detail", str(result))
        for suite, selected in ((d.STREAM, {name}), (d.SERVICES, {"unrelated_test"})):
            with self.subTest(suite=suite, selected=selected), self.assertRaises(d.PrivacyError):
                d.libtest_result(raw, suite, selected, 101)

    def test_negative_privacy_values_never_enter_any_projection(self):
        for suite, name, bad in (
            (d.SERVICES, d.POWERSHELL_TEST[2], (
                "ASF_QA_DETAIL:ide.ps.failure=synthetic_bearer_secret",
                "ASF_QA_DETAIL:ide.ps.ready=C:\\private\\fixture.ps1",
                "ASF_QA_DETAIL:ide.ps.output=terminal-private-output",
                "ASF_QA_DETAIL:ide.ps.cursor_queries=5000",
                "ASF_QA_CHECKPOINT:ide.ps.made_up",
            )),
            (d.MULTI, d.ISOLATION_TEST[2], (
                "ASF_QA_DETAIL:isolation.private_token=synthetic_bearer_secret",
                "ASF_QA_DETAIL:isolation.delivery_a_status=/fixture/unauthorized/home",
                "ASF_QA_DETAIL:isolation.deleted_status=5999",
                "ASF_QA_DETAIL:isolation.mcp_config_b=prose",
                "ASF_QA_CHECKPOINT:isolation.unknown_stage",
            )),
        ):
            for marker in bad:
                with self.subTest(suite=suite), self.assertRaises(d.PrivacyError):
                    d.libtest_result(transcript(name, marker), suite, {name}, 0)

    def test_sentinel_failure_and_unconfirmed_cleanup_are_not_success(self):
        name = d.POWERSHELL_TEST[2]
        for key in ("ide.ps.parent_sentinel", "ide.ps.credential_filtered", "ide.ps.cleanup"):
            observations = {**ps_fields(), key: 0}
            report = d.libtest_result(transcript(name, diagnostics(observations)), d.SERVICES, {name}, 0)
            self.assertFalse(d.assertions_pass(d.SERVICES, report, {name}, set()))

    def test_missing_test_and_staged_instead_of_actual_libtest_are_rejected(self):
        for raw in (b"", b"fixture output", transcript("unobserved_test", "")):
            with self.assertRaises(d.PrivacyError):
                d.libtest_result(raw, d.MULTI, {d.ISOLATION_TEST[2]}, 0)

    def test_invalid_executable_digest_prevents_launch(self):
        lane = d.Lane(d.ROOT, {"target": d.TARGETS["windows"], "lane": "windows", "diagnosticSource": "2" * 40})
        exe = d.Executable(Path("fixture"), "1" * 64)
        with patch.object(d, "executable_digest", return_value="2" * 64), \
                patch.object(d, "clean_source"), patch.object(d, "capture") as capture, patch.object(lane, "emit"):
            self.assertEqual(lane.case("powershell-01-fresh", d.SERVICES, exe)["classification"],
                             "INVALID_EXECUTABLE_PROVENANCE")
            self.assertEqual(lane.case("powershell-01-fresh", d.SERVICES, None)["state"], "BLOCKED")
            capture.assert_not_called()

    def test_full_aggregate_binds_receipts_to_binaries_and_requires_all_stages(self):
        sha = "a" * 64
        rows = [make_row("native-host", {"completed": True})]
        for suite, label, _ in d.WINDOWS_BUILDS:
            build = {"profile": "debug", "cargo": {"new": 1, "reused": 0}, "executables": {
                suite.identity: {"sha256": sha, "testSourceSha256": sha256(suite.source.read_bytes()).hexdigest()},
            }}
            rows.append(make_row(label + "-build", build))
            for case in d.WINDOWS_CASES[suite]:
                names, ignored = d.test_inventory(suite, case.selector, False)
                proof = {"suite": suite.identity, "binarySha256": sha, "libtestSeconds": 1,
                         "threading": "serial" if case.serial else "normal",
                         "contentionWorkers": int(case.contention), "syntheticInheritedGit": case.inherited_git,
                         "counts": {"passed": len(names) - len(ignored), "failed": 0, "ignored": len(ignored)},
                         "cases": {name: {"state": "ignored" if name in ignored else "ok", "checkpoints": [],
                                         "classification": "COMPLETE",
                                         "observations": ps_fields() if name == d.POWERSHELL_TEST[2] else {}}
                                   for name in names}}
                rows.append(make_row(case.step, proof))
        self.assertTrue(d.aggregate("windows", rows))
        self.assertFalse(d.aggregate("windows", rows[:-1]))
        for key, value in (("binarySha256", "b" * 64), ("counts", {}), ("cases", {}), ("injected", "private-path")):
            variant = deepcopy(rows)
            variant[2]["evidence"][key] = value
            self.assertFalse(d.aggregate("windows", variant))


if __name__ == "__main__":
    unittest.main()
