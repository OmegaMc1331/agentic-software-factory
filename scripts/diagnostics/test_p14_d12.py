import json
import os
import unittest
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import p14_d12 as driver
import p14_d12_results as results
from ci_privacy import PrivacyError
from ci_rust import POWERSHELL_SUCCESS


HEAD = "1" * 40
EXE = "2" * 64


def native_probe():
    row = dict.fromkeys(results.BOOLEAN, True)
    row.update(input_writes=1, snapshot_bytes=0, live_chunks=2, cursor_queries=1, cursor_responses=1,
               startup_ms=320, command_ms=20, cleanup_ms=40, failure=None, journal_state="observed", proof="missing",
               journal=["input_consumed", "credential_started", "sentinel_absent", "marker_prepared", "marker_emitted"],
               identity={"version": "5.1.26100.9818", "desktop": True, "bitness": 64, "consoleHost": True,
                         "inputRedirected": False, "outputRedirected": False, "loadedReadLine": "2.0.0",
                         "availableReadLine": None, "inputMode": None, "outputMode": None})
    row["auxiliary_marker"] = False
    return row


def projected(row, case="credential-filter"):
    return results.projected_probe([b"ASF_R12_PROBE:" + json.dumps(row).encode()], case)


def original(observations=None, checkpoints=None):
    fields = {"ide.ps." + name: 1 for name in POWERSHELL_SUCCESS}
    fields.update({"ide.ps.parent_sentinel": 1, "ide.ps.cursor_queries": 1, "ide.ps.cursor_responses": 1})
    return {"observations": fields if observations is None else observations, "checkpoints": checkpoints or []}


def receipt(step, state="PASS", classification="CONTROL_PASSED", code=0, evidence=None):
    return {"step": step, "state": state, "classification": classification, "exit": code, "seconds": 0.1, "evidence": evidence or {}}


def plan_receipts():
    rows = [receipt("native-host")]
    for plan in driver.PLAN:
        build = plan if isinstance(plan, driver.Build) else plan.build
        source = driver.PRODUCT if build.baseline else HEAD
        evidence = {"sourceCommit": source, "binarySha256": EXE}
        if isinstance(plan, driver.Build):
            evidence.update(testSourceSha256=EXE, suite=f"{build.package}/{build.name}", profile="debug")
            rows.append(receipt(plan.step, classification="VERIFIED_BUILD", evidence=evidence))
            continue
        evidence.update(tests={plan.selector or "fixed_case": "ok"}, counts={"failed": 0})
        classification = "CONTROL_PASSED"
        state = "PASS"
        if build == driver.BASELINE and plan.selector != driver.CMD:
            evidence.update(original=original(), tests={driver.ORIGINAL: "ok"})
            if not plan.selector:
                evidence["tests"].update(dict.fromkeys(driver.IGNORED, "ignored"))
            classification = "NOT_REPRODUCED" if plan.step == "historical-baseline" else "ORIGINAL_PASSED"
        if plan.probe:
            evidence["probe"] = {"parent_sentinel": True, "inputConsumption": "OBSERVED", "stopped": True, "reaped": True,
                                 "credentialOutcome": "PRESENT" if plan.probe == "credential-positive" else "ABSENT",
                                 "credentialCheck": "EXECUTED"}
            if plan.probe in {"credential-positive", "file-missing", "file-unexpected"}:
                state, classification = "CONTROL", "EXPECTED_CONTROL"
        rows.append(receipt(plan.step, state, classification, evidence=evidence))
    return rows


class WorkflowContract(unittest.TestCase):
    def event(self):
        env = {"GITHUB_RUN_ID": "15", "GITHUB_REPOSITORY_ID": "1331414491", "GITHUB_EVENT_NAME": "push",
               "GITHUB_REF": driver.REF, "GITHUB_SHA": HEAD, "GITHUB_JOB": "windows", "GITHUB_RUN_ATTEMPT": "1",
               "GITHUB_WORKFLOW_REF": f"{driver.REPO}/{driver.WORKFLOW}@{driver.REF}"}
        event = {"created": True, "forced": False, "deleted": False, "after": HEAD, "before": "0" * 40,
                 "ref": driver.REF, "repository": {"id": 1331414491}}
        return env, event

    def test_exact_creation_only(self):
        env, event = self.event()
        self.assertEqual(driver.verify_event(HEAD, env, event)["productSource"], driver.PRODUCT)
        for field in ("created", "forced", "deleted", "after", "before", "ref", "repository"):
            broken = deepcopy(event)
            broken[field] = None
            with self.subTest(field=field), self.assertRaises((PrivacyError, AttributeError)):
                driver.verify_event(HEAD, env, broken)
        for field in env:
            with self.subTest(field=field), self.assertRaises(PrivacyError):
                driver.verify_event(HEAD, {**env, field: "invalid"}, event)

    def test_reachable_independent_executions(self):
        want = ("baseline-build historical-baseline probe-build environment input-startup-crlf input-prompt-crlf "
                "input-prompt-cr input-prompt-split-cr input-prompt-basic credential-filter credential-positive "
                "file-write file-read file-missing file-unexpected transport marker-parser original-services-serial "
                "original-services-normal original-fresh original-contention cmd stream-build cursor-regressions "
                "runtime-build runtime-pty runtime-snapshot supervision-build supervision-cancel supervision-descendants").split()
        self.assertEqual([item.step for item in driver.PLAN], want)
        self.assertEqual(driver.PLAN[1].selector, driver.ORIGINAL)
        self.assertTrue(driver.PLAN[1].build.baseline)
        cases = {item.step: item for item in driver.PLAN if isinstance(item, driver.Case)}
        self.assertTrue(cases["original-services-serial"].serial)
        self.assertFalse(cases["original-services-normal"].serial)
        self.assertTrue(cases["original-contention"].contention)
        for name in results.CASES:
            self.assertEqual(cases[name].probe, name)
            self.assertEqual(cases[name].selector, results.PROBE)

    def test_setup_blocks_all_and_failed_probes_do_not_skip_acceptance(self):
        for setup, executed in ((False, []), (True, [item.step for item in driver.PLAN])):
            actual = []
            class Lane:
                source = {"diagnosticSource": HEAD}
                env = {}

                def run(self, *_):
                    return receipt("native-host", "PASS" if setup else "FAIL")

                def build(self, item):
                    actual.append(item.step)
                    return receipt(item.step, "FAIL")

                case = build

                def emit(self, *_args, **_fields):
                    pass

            self.assertEqual(driver.execute(Lane()), 1)
            self.assertEqual(actual, executed)

    def test_invalid_binary_and_absent_build_block_launch(self):
        case = driver.PLAN[1]
        with patch.object(driver, "clean"), patch.object(driver.Lane, "emit"), patch.object(driver, "exe_digest", return_value="3" * 64):
            lane = driver.Lane(driver.ROOT, {"diagnosticSource": HEAD}, driver.ROOT)
            self.assertEqual(lane.case(case)["classification"], "EXECUTABLE_UNAVAILABLE")
            lane.binaries[case.build] = (driver.ROOT, EXE)
            self.assertEqual(lane.case(case)["classification"], "INVALID_EXECUTABLE_PROVENANCE")

    def test_windows_executable_file_identity(self):
        with TemporaryDirectory() as folder:
            target = Path(folder).resolve()
            deps = target / "debug/deps"
            deps.mkdir(parents=True)
            binary = deps / "fixture.exe"
            pe = bytearray(128)
            pe[:2] = b"MZ"
            pe[60:64] = b"\x40\0\0\0"
            pe[64:70] = b"PE\0\0\x64\x86"
            binary.write_bytes(pe)
            binary.chmod(0o700)
            self.assertEqual(driver.exe_digest(binary, target), sha256(pe).hexdigest())
            with self.assertRaises((PrivacyError, OSError)):
                driver.exe_digest(binary, target.parent)
            copied_name = deps / "linked.exe"
            os.link(binary, copied_name)
            with self.assertRaises(PrivacyError):
                driver.exe_digest(binary, target)

    def test_complete_plan_and_negative_aggregation(self):
        rows = plan_receipts()
        self.assertEqual(driver.aggregate(rows, HEAD), {"investigation": "COMPLETE", "acceptance": "PASS"})
        for name in (item.step for item in driver.PLAN):
            self.assertNotEqual(driver.aggregate([row for row in rows if row["step"] != name], HEAD)["acceptance"], "PASS")
        for step, changes in (("credential-filter", {"binarySha256": "0" * 64}), ("baseline-build", {"sourceCommit": HEAD}),
                              ("file-write", {"sourceCommit": driver.PRODUCT}), ("credential-filter", {"probe": {}}),
                              ("original-services-normal", {"tests": {"skipped_original": "ok"}})):
            data = deepcopy(rows)
            next(row for row in data if row["step"] == step)["evidence"].update(changes)
            self.assertEqual(driver.aggregate(data, HEAD)["acceptance"], "FAIL")
        rows[-1]["state"] = "FAIL"
        self.assertEqual(driver.aggregate(rows, HEAD)["acceptance"], "FAIL")


class ProjectionContract(unittest.TestCase):
    def test_sentinel_filter_and_detectable_control(self):
        row = native_probe()
        self.assertEqual(projected(row)[:2], ("PASS", "PROBE_OBSERVED"))
        row["journal"][2] = "sentinel_present"
        self.assertEqual(projected(row)[:2], ("FAIL", "SENTINEL_PRESENT"))
        self.assertEqual(projected(row, "credential-positive")[:2], ("CONTROL", "EXPECTED_CONTROL"))

    def test_parent_sentinel_required(self):
        row = native_probe()
        row["parent_sentinel"] = False
        with self.assertRaises(PrivacyError):
            projected(row)

    def test_independent_observation_when_terminal_marker_missing(self):
        row = native_probe()
        row.update(raw_result=False, sgr_result=False, second_snapshot_result=False, final_marker=False, failure="result_timeout")
        state, _, detail = projected(row)
        self.assertEqual(state, "UNRESOLVED")
        self.assertEqual(detail["credentialOutcome"], "ABSENT")
        self.assertEqual(detail["markerTransport"], "EMITTED_NOT_OBSERVED")
        row.update(proof="exact", journal=["input_consumed", "write_started", "write_completed", "marker_prepared", "marker_emitted"])
        state, _, detail = projected(row, "file-write")
        self.assertEqual((state, detail["writeOutcome"], detail["proof"]), ("UNRESOLVED", "SUCCESS", "exact"))

    def test_input_write_does_not_infer_execution_or_absence(self):
        row = native_probe()
        row.update(raw_result=False, sgr_result=False, second_snapshot_result=False, final_marker=False, failure="result_timeout",
                   journal_state="missing", journal=[], identity=None)
        state, _, detail = projected(row)
        self.assertEqual((state, detail["inputConsumption"], detail["credentialOutcome"], detail["credentialCheck"]),
                         ("UNRESOLVED", "UNKNOWN", "UNKNOWN", "RESULT_NOT_RECEIVED"))

    def test_failed_cleanup_cannot_pass(self):
        row = native_probe()
        row["reaped"] = False
        self.assertEqual(projected(row)[0], "FAIL")

    def test_arbitrary_private_values_are_rejected(self):
        for key, value in (("journal", ["input_consumed", "credential_value_example"]), ("failure", "private-path/example"),
                           ("unknownField", "sensitive_value_example"), ("input_writes", 99999), ("stopped", 1),
                           ("journal", ["input_consumed", "sentinel_absent", "credential_started"]),
                           ("journal", ["input_consumed", "credential_started", "sentinel_absent", "sentinel_present"])):
            with self.subTest(key=key), self.assertRaises(PrivacyError):
                projected({**native_probe(), key: value})
        row = native_probe()
        row["identity"]["loadedReadLine"] = "private-path/powershell-module"
        with self.assertRaises(PrivacyError):
            projected(row)

    def test_extra_and_malformed_receipts_are_rejected(self):
        line = b"ASF_R12_PROBE:" + json.dumps(native_probe()).encode()
        for lines in ([], [line, line], [b"prefix " + line], [b'ASF_R12_PROBE:{"key":1,"key":2}'], [b"ASF_R12_PROBE:" + b"0" * 4097]):
            with self.assertRaises(PrivacyError):
                results.projected_probe(lines, "credential-filter")

    def test_historical_result_is_control_only(self):
        fields = {"ide.ps." + name: 1 for name in ("parent_sentinel", "ready", "command_sent", "stopped", "cleanup", "cursor_queries", "cursor_responses")}
        fields["ide.ps.failure"] = "marker_timeout"
        old = original(fields, ["ide.ps.completion"])
        tests = {"tests": {driver.ORIGINAL: "FAILED"}, "counts": {"failed": 1}}
        self.assertEqual(results.acceptance(old, tests, True, set()), ("CONTROL", "REPRODUCED_MARKER_TIMEOUT"))
        self.assertEqual(results.acceptance(old, tests, False, set()), ("FAIL", "MARKER_TIMEOUT"))
        fields["ide.ps.parent_sentinel"] = 0
        with self.assertRaises(PrivacyError):
            results.acceptance(old, tests, True, set())

    def test_raw_non_target_output_and_malformed_checkpoints_are_rejected(self):
        header = f"---- {driver.ORIGINAL} stdout ----".encode()
        for lines in ([b"ASF_QA_DETAIL:ide.ps.ready=1"], [header, b"ASF_QA_DETAIL:ide.ps.ready=synthetic-secret"],
                      [header, b"ASF_QA_CHECKPOINT:ide.ps.unknown"], [header, b"ASF_QA_DETAIL:ide.ps.command_sent=1"] * 2):
            with self.assertRaises(PrivacyError):
                results.original_powershell(lines)


if __name__ == "__main__":
    unittest.main()
