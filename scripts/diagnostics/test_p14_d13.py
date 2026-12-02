"""Check D13's coverage, iteration gates and fail-closed public projections."""

from copy import deepcopy
import json
import unittest
from unittest.mock import patch

import p14_d13 as driver
from p14_d13_results import CASES, COMPARE, ORIGINAL, RECONSTRUCT, differential, project, verified_observation
from ci_rust import POWERSHELL_SUCCESS

HEAD = "a" * 40
ENV_COUNT = 25
IDENTITY = {"version": "5.1.1.1", "edition": "desktop", "bitness": 64, "host": "console", "stdin": 0, "stdout": 0,
            "loaded": "none", "available": "2.0.0", "input_mode": 503, "output_mode": 7, "root": "authorized",
            "journal_write": "ok", "journal_read": "ok"}


def observation(name):
    harness, recipe = CASES[name]
    startup = name.startswith("startup")
    outcome = ("STARTUP_OBSERVED" if name == "startup" else "EVALUATED" if name in (*COMPARE, "asf-d12-bootstrap", "asf-function")
               else "UNKNOWN" if name in {"startup-positive", "asf-credential"} else "OP_OK")
    return {
        "case": name, "harness": harness,
        "configuration": {"recipe": recipe, "backend": "system", "rootBounded": True, "parentSentinel": True,
                          "filteredKeyCount": ENV_COUNT, "rows": 28, "cols": 100, "deadlineMs": 10_000,
                          "cursorPolicy": "dsr_home", "frame": "crlf"},
        "session": {"started": True, "startupObserved": True, "inputAttempted": not startup, "inputFlushed": not startup,
                    "liveResult": True, "snapshotResult": True, "queries": 1, "responses": 1, "failure": None,
                    "startupMs": 330, "inputMs": None if startup else 250, "cleanupMs": 40,
                    "stopped": True, "reaped": True, "outputClosed": True, "childExit": 1},
        "result": outcome, "credential": ("PRESENT" if name == "startup-positive" else "ABSENT" if name in {"startup", "asf-credential"} else "NOT_RUN"),
        "startup": IDENTITY.copy() if name == "startup" else {}, "startupIdentityRejected": False,
        "fileProof": "EXACT" if name in {"startup", "asf-write", "asf-journal"} else "NOT_RUN",
    }


def timeout(row):
    row["session"].update(liveResult=False, snapshotResult=False, failure="result_timeout")
    row["result"] = "UNKNOWN"


class FixtureLane:
    source = {"diagnosticSource": HEAD}
    count = ENV_COUNT

    def __init__(self):
        self.calls = []
        self.output = []
        self.inline = "PASS"
        self.original = "PASS"
        self.fail_build = None

    def row(self, step, state, category, code=None, seconds=None, evidence=None):
        self.calls.append(step)
        item = {"step": step, "state": state, "classification": category, "exit": code, "seconds": seconds, "evidence": evidence or {}}
        self.output.append(item)
        return item

    def build(self, build):
        if self.fail_build == build:
            return self.row(build.step, "FAIL", "COMPILATION_FAILURE", 101, 1)
        return self.row(build.step, "PASS", "VERIFIED_BUILD", 0, 1, {
            "suite": build.package + "/" + build.test, "profile": "debug", "testSourceSha256": "c" * 64,
            "sourceCommit": driver.PRODUCT if build == driver.BASELINE else HEAD, "binarySha256": build.test[0] * 64 if build.test[0] in "abcdef" else "b" * 64,
        })

    def case(self, name):
        build = (driver.BASELINE if name in {"original-acceptance", "native-cmd"} else driver.REFERENCE
                 if name in COMPARE[1:] else driver.ASF)
        if self.fail_build == build:
            return self.row(name, "BLOCKED", "EXECUTABLE_UNAVAILABLE")
        proof = next(row["evidence"] for row in self.output if row["step"] == build.step)
        common = {key: proof[key] for key in ("sourceCommit", "binarySha256")}
        if name in CASES:
            data = observation(name)
            if name == "asf-inline" and self.inline != "PASS":
                timeout(data)
            state, data = verified_observation(data, name, ENV_COUNT)
            return self.row(name, state, "OBSERVED", 0, 1, {**data, **common})
        if name == "original-acceptance":
            evidence = {"test": ORIGINAL, "observations": {"ide.ps." + key: 1 for key in POWERSHELL_SUCCESS |
                        {"parent_sentinel", "cursor_queries", "cursor_responses"}}, "checkpoints": [], **common}
            return self.row(name, self.original, "OBSERVED", 0 if self.original == "PASS" else 101, 1, evidence)
        return self.row(name, "PASS", "OBSERVED", 0, 1, common)

    def record(self, kind, **outcome):
        self.output.append({"kind": kind, **outcome})


def campaign(lane=None):
    lane = lane or FixtureLane()
    with patch.object(driver, "actual_host", return_value={}):
        lane.baseline = None
        code = driver.execute(lane)
    return lane, code


class ObservationContracts(unittest.TestCase):
    def test_exact_stage_and_harness_evidence(self):
        for name in CASES:
            with self.subTest(name=name):
                self.assertEqual(verified_observation(observation(name), name, ENV_COUNT)[0], "PASS")

    def test_private_and_unknown_fields_are_rejected(self):
        for value in ["synthetic-secret", "C:\\private\\win", {"unrestricted": "transcript"}, "5.1.123456"]:
            with self.subTest(value=value):
                row = observation("startup")
                row["startup"]["version"] = value
                with self.assertRaises((ValueError, TypeError)):
                    verified_observation(row, "startup", ENV_COUNT)
        row = observation("asf-inline")
        row["rawTerminal"] = "synthetic output"
        with self.assertRaises(ValueError):
            verified_observation(row, "asf-inline", ENV_COUNT)

    def test_missing_identity_or_journal_health(self):
        for field in ("version", "journal_write", "journal_read"):
            row = observation("startup")
            del row["startup"][field]
            self.assertEqual(verified_observation(row, "startup", ENV_COUNT)[0], "UNRESOLVED")

    def test_echo_cannot_be_promoted_to_execution(self):
        row = observation("asf-inline")
        row["session"].update(liveResult=False, snapshotResult=False)
        with self.assertRaises(ValueError):
            verified_observation(row, "asf-inline", ENV_COUNT)

    def test_absent_parent_injection_rejected(self):
        row = observation("startup")
        row["configuration"]["parentSentinel"] = False
        with self.assertRaises(ValueError):
            verified_observation(row, "startup", ENV_COUNT)

    def test_unavailable_filter_is_not_absence(self):
        row = observation("asf-credential")
        timeout(row)
        row["credential"] = "UNAVAILABLE"
        self.assertEqual(verified_observation(row, "asf-credential", ENV_COUNT)[0], "UNRESOLVED")
        row["credential"] = "ABSENT"
        with self.assertRaises(ValueError):
            verified_observation(row, "asf-credential", ENV_COUNT)

    def test_independent_positive_vs_leak(self):
        positive = observation("startup-positive")
        self.assertEqual(verified_observation(positive, "startup-positive", ENV_COUNT)[0], "PASS")
        leaked = observation("startup")
        leaked["credential"] = "PRESENT"
        self.assertEqual(verified_observation(leaked, "startup", ENV_COUNT)[0], "FAIL")

    def test_failed_cleanup(self):
        row = observation("portable-inline")
        row["session"].update(reaped=False, failure="cleanup")
        self.assertEqual(verified_observation(row, "portable-inline", ENV_COUNT)[0], "FAIL")

    def test_result_must_come_from_expected_libtest_output(self):
        receipt = json.dumps(observation("asf-inline")).encode()
        line = b"ASF_R13_TERMINAL:" + receipt
        selected = b"test r13_asf_observation ... ok\n"
        total = b"test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 2 filtered out; finished in 0.1s\n"
        header = b"---- r13_asf_observation stdout ----\n"
        valid = selected + header + line + b"\n" + total
        self.assertEqual(project(valid, "asf-inline", "r13_asf_observation", 0, ENV_COUNT)[0], "PASS")
        for invalid in (valid.replace(header, b""), valid.replace(header, b"---- unexpected stdout ----\n"),
                        valid.replace(line, line + b"\n" + line), valid.replace(b'"case":', b'"case": "asf-inline", "case":')):
            with self.assertRaises(ValueError):
                project(invalid, "asf-inline", "r13_asf_observation", 0, ENV_COUNT)


class WorkflowCoverage(unittest.TestCase):
    def test_receipt_plan_and_all_paths(self):
        lane, code = campaign()
        self.assertEqual(lane.calls, list(driver.EXPECTED))
        self.assertEqual(len(lane.calls), 19)
        self.assertEqual(code, 0)
        self.assertEqual(lane.output[-1]["investigation"], "COMPLETE")

    def test_executable_compile_failure_allows_independent_cases(self):
        lane = FixtureLane()
        lane.fail_build = driver.ASF
        lane, code = campaign(lane)
        self.assertNotEqual(code, 0)
        stages = {row["step"]: row["state"] for row in lane.output[:-1]}
        self.assertEqual(stages["asf-inline"], "BLOCKED")
        self.assertEqual(stages["portable-inline"], "PASS")
        self.assertEqual(stages["native-inline"], "PASS")
        self.assertEqual(stages["original-acceptance"], "PASS")

    def test_reconstruct_deferred_when_minimal_unavailable(self):
        lane = FixtureLane()
        lane.inline = "UNRESOLVED"
        lane.original = "FAIL"
        lane, code = campaign(lane)
        stages = {row["step"]: row["state"] for row in lane.output[:-1]}
        self.assertEqual(code, 1)
        self.assertTrue(all(stages[name] == "DEFERRED" for name in RECONSTRUCT))
        self.assertEqual(lane.output[-1]["investigation"], "COMPLETE")
        self.assertEqual(lane.output[-1]["acceptance"], "FAIL")
        self.assertEqual(lane.output[-1]["comparison"]["case"], "A")

    def test_missing_reference_or_original_fails_aggregate(self):
        lane, _ = campaign()
        for omitted in ("portable-inline", "native-inline", "original-acceptance"):
            rows = [row for row in lane.output[:-1] if row["step"] != omitted]
            self.assertEqual(driver.summarize(rows, HEAD)["investigation"], "INCOMPLETE")

    def test_actual_provenance_and_required_proofs_are_checked(self):
        lane, _ = campaign()
        for name, key, replace in (
            ("portable-inline", "binarySha256", "d" * 64),
            ("original-acceptance", "sourceCommit", "d" * 40),
            ("original-acceptance", "observations", {}),
            ("startup", "startup", {}),
            ("native-inline", "configuration", {"deadlineMs": 1}),
        ):
            rows = deepcopy(lane.output[:-1])
            row = next(item for item in rows if item["step"] == name)
            row["evidence"][key] = replace
            result = driver.summarize(rows, HEAD)
            self.assertEqual(result["investigation"], "INCOMPLETE")
            self.assertNotEqual(result["acceptance"], "PASS")

    def test_uncontrolled_backend_difference(self):
        rows = {name: observation(name) for name in COMPARE}
        rows["portable-inline"]["configuration"]["backend"] = "sideloaded"
        self.assertEqual(differential(rows)["configuration"], "MISMATCH")

    def test_differential_cases_are_distinct(self):
        for failed, expected in (([], "D"), (COMPARE[:1], "A"), (COMPARE[:2], "B"), (COMPARE, "C")):
            rows = {name: observation(name) for name in COMPARE}
            for name in failed:
                timeout(rows[name])
            self.assertEqual(differential(rows)["case"], expected)

    def test_reported_success_conflicting_with_evidence(self):
        lane = FixtureLane()
        lane.original = "FAIL"
        lane, code = campaign(lane)
        altered = {**lane.output[-1], "acceptance": "PASS"}
        actual = driver.summarize(lane.output[:-1], HEAD)
        self.assertEqual(code, 1)
        self.assertNotEqual(altered["acceptance"], actual["acceptance"])

    def test_event_requires_exact_created_branch_and_first_attempt(self):
        env = {"GITHUB_RUN_ID": "1", "GITHUB_REPOSITORY_ID": str(driver.REPO_ID), "GITHUB_REF": driver.REF,
               "GITHUB_SHA": HEAD, "GITHUB_EVENT_NAME": "push", "GITHUB_JOB": "windows", "GITHUB_RUN_ATTEMPT": "1",
               "GITHUB_WORKFLOW_REF": f"{driver.REPO}/{driver.WORKFLOW}@{driver.REF}"}
        event = {"ref": driver.REF, "after": HEAD, "before": "0" * 40, "created": True, "forced": False, "deleted": False,
                 "repository": {"id": driver.REPO_ID}}
        self.assertEqual(driver.verify_event(HEAD, env, event)["diagnosticSource"], HEAD)
        for key, value in (("forced", True), ("created", False), ("after", "b" * 40), ("before", "b" * 40)):
            with self.assertRaises(ValueError):
                driver.verify_event(HEAD, env, {**event, key: value})
        for key, value in (("GITHUB_RUN_ATTEMPT", "2"), ("GITHUB_EVENT_NAME", "workflow_dispatch"), ("GITHUB_JOB", "other")):
            with self.assertRaises(ValueError):
                driver.verify_event(HEAD, {**env, key: value}, event)


if __name__ == "__main__":
    unittest.main()
