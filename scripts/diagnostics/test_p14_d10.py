"""D10 coverage, receipt completeness and privacy contracts."""

from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
from stat import S_IEXEC
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import p14_d10 as d10
from d10_receipts import CORE_SUCCESS, libtest, success_cases
from ci_privacy import PrivacyError

CORE = d10.CORE_QUOTA_TEST
PRIVATE = "fixture-private-person/:fake-test-only-secret"


def control(scope, observations=None):
    return {scope[2]: {"state": "ok", "checkpoints": [], "observations": observations or {}}}


def fixture(step, evidence=None):
    suite = d10.API if step.startswith("api-") else d10.RUNTIME if step.startswith("runtime-") else d10.CORE
    body = {"binarySha256": "a" * 64, "suite": "/".join(suite)}
    if step.endswith("-build"):
        body["testSourceSha256"] = "b" * 64
    elif step in d10.RELATED:
        body = {"tests": 1, "passed": 1, "failed": 0, "ignored": 0}
    else:
        negative = step == "api-child-failure"
        count = 7 if step in {"api-serial", "api-normal", "core-serial", "core-normal"} else 1
        observed = (evidence or {}).get("cases", {})
        cases = {f"controlled_{index}": {"state": "FAILED" if negative else "ok"} for index in range(count - len(observed))}
        body.update({"cases": cases | observed, "counts": {"passed": 0 if negative else count,
                     "failed": 1 if negative else 0, "ignored": 0}})
        if negative:
            body["childFailurePropagated"] = True
    return d10.row(step, "PASS", "PASS", exit_code=101 if step == "api-child-failure" else 0,
                   seconds=0.01, evidence=body)


class Lane:
    def __init__(self, root, *, failed=(), no_executables=(), missing_control=()):
        self.folder = root
        self.calls = []
        self.failed = failed
        self.no_executables = no_executables
        self.missing_control = missing_control

    def build(self, step, suite):
        self.calls.append((step, suite, {}))
        if step in self.no_executables:
            return d10.row(step, "FAIL", "COMPILATION_FAILURE", exit_code=101), None
        return fixture(step), object()

    def case(self, step, suite, executable, **arguments):
        if not executable:
            return d10.blocked(step, "EXECUTABLE_UNAVAILABLE")
        self.calls.append((step, suite, arguments))
        cases = {}
        if step in {"api-serial", "api-normal"} and "api" not in self.missing_control:
            cases = control(d10.SCREENING_TEST)
        if step in {"core-serial", "core-normal"} and "core" not in self.missing_control:
            cases = control(d10.CORE_SCREENING_TEST, CORE_SUCCESS[d10.CORE_SCREENING_TEST])
        return self.result(step, {"cases": cases})

    def component(self, package):
        self.calls.append((package, None, {}))
        return self.result(package, {"passed": 1})

    def result(self, step, evidence):
        if step in self.failed:
            return d10.row(step, "FAIL", "TEST_FAILURE", exit_code=101, evidence=evidence)
        return fixture(step, evidence)

    def contaminated(self, fixture_value):
        return {"synthetic": fixture_value}


class CampaignTests(unittest.TestCase):
    def campaign(self, **conditions):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as tmp:
            lane = Lane(Path(tmp), **conditions)
            emitted = {}
            result = d10.campaign(lane, lambda group, passed, items: emitted.setdefault(group, (passed, items)))
            self.assertEqual(set(emitted), set(d10.GROUPS))
            return lane.calls, result

    def test_all_cases_reachable_with_original_selectors(self):
        calls, result = self.campaign()
        by_step = {name: (suite, kwargs) for name, suite, kwargs in calls}
        self.assertEqual(set(by_step), {step for steps in d10.GROUPS.values() for step in steps})
        self.assertTrue(d10.aggregate(result))
        self.assertEqual(by_step["api-setting-replay"][1]["selector"], d10.SETTINGS_TEST[2])
        self.assertEqual(by_step["api-shutdown-replay"][1]["selector"], d10.SHUTDOWN_TEST[2])
        self.assertEqual(by_step["quota-metadata"][1]["selector"], d10.CORE_QUOTA_TEST[2])
        self.assertEqual(by_step["policy-metadata"][1]["selector"], d10.CORE_POLICY_TEST[2])
        self.assertEqual(by_step["core-serial"][1]["expected"], CORE_SUCCESS)
        self.assertTrue(by_step["core-serial"][1]["serial"])
        self.assertFalse(by_step["core-normal"][1].get("serial", False))
        self.assertTrue(by_step["api-serial"][1]["serial"])
        self.assertFalse(by_step["api-normal"][1].get("serial", False))
        self.assertTrue(by_step["api-child-failure"][1]["negative"])
        self.assertTrue(all(by_step[name][1]["environment"]["synthetic"]
                            for name in d10.GROUPS["c-core-contamination"]))

    def test_core_failure_leaves_policy_and_api_lifecycle_reachable(self):
        calls, result = self.campaign(failed={"core-serial"})
        reached = {name for name, *_ in calls}
        self.assertLessEqual(set(d10.GROUPS["e-api-lifecycle"]) | set(d10.RELATED), reached)
        self.assertFalse(d10.aggregate(result))

    def test_api_failure_preserves_other_groups_and_valid_independent_lifecycle(self):
        calls, result = self.campaign(failed={"api-normal"})
        self.assertIn("api-shutdown-replay", {name for name, *_ in calls})
        self.assertFalse(d10.aggregate(result))

    def test_policy_failure_remains_fatal_but_does_not_stop_lifecycle(self):
        calls, result = self.campaign(failed={"factory-policy"})
        self.assertIn("api-child-failure", {name for name, *_ in calls})
        self.assertFalse(d10.aggregate(result))

    def test_lifecycle_failure_remains_fatal(self):
        _, result = self.campaign(failed={"api-shutdown-replay"})
        self.assertFalse(d10.aggregate(result))

    def test_compilation_failure_blocks_only_executable_consumers(self):
        calls, result = self.campaign(no_executables={"core-build"})
        self.assertTrue(all(item["state"] == "BLOCKED" for item in result["c-core-contamination"]))
        self.assertNotIn("core-serial", {name for name, *_ in calls})
        self.assertIn("api-shutdown-replay", {name for name, *_ in calls})
        self.assertFalse(d10.aggregate(result))

    def test_missing_api_executable_blocks_its_lifecycle(self):
        calls, result = self.campaign(no_executables={"api-build"})
        self.assertNotIn("api-shutdown-replay", {name for name, *_ in calls})
        self.assertTrue(all(item["classification"] == "EXECUTABLE_UNAVAILABLE" for item in result["e-api-lifecycle"]))
        self.assertFalse(d10.aggregate(result))

    def test_failed_security_prerequisite_blocks_replay(self):
        calls, result = self.campaign(missing_control={"api", "core"})
        self.assertNotIn("quota-metadata", {name for name, *_ in calls})
        self.assertNotIn("api-shutdown-replay", {name for name, *_ in calls})
        self.assertFalse(d10.aggregate(result))

    def test_missing_or_malformed_receipts_prevent_pass(self):
        _, result = self.campaign()
        for failure in ("group", "row", "malformed", "forged-pass"):
            with self.subTest(failure=failure):
                modified = deepcopy(result)
                if failure == "group":
                    del modified["d-components"]
                elif failure == "row":
                    modified["e-api-lifecycle"].pop()
                elif failure == "malformed":
                    modified["e-api-lifecycle"][0]["exit"] = False
                else:
                    modified["e-api-lifecycle"][0]["evidence"] = {}
                self.assertFalse(d10.aggregate(modified))


class ProjectionTests(unittest.TestCase):
    def capture(self, *extra):
        name = CORE[2]
        lines = ["running 1 test", f"test {name} ... ok", "successes:", f"---- {name} stdout ----"]
        lines.extend(f"ASF_QA_DETAIL:{key}={value}" for key, value in CORE_SUCCESS[CORE].items())
        lines.extend(extra)
        lines.extend(["successes:", name, "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 6 filtered out; finished in 1.36s"])
        return "\n".join(lines).encode("ascii")

    def test_valid_success_requires_actual_result_and_checkpoint_evidence(self):
        raw = self.capture()
        result = libtest(raw, *CORE[:2], {CORE[2]}, 0)
        self.assertTrue(success_cases(result, {CORE: CORE_SUCCESS[CORE]}))
        missing = libtest(raw.replace(b"ASF_QA_DETAIL:core.quota.process_started=1\n", b""), *CORE[:2], {CORE[2]}, 0)
        self.assertFalse(success_cases(missing, {CORE: CORE_SUCCESS[CORE]}))
        with self.assertRaises(PrivacyError):
            libtest(raw.replace(b"test result:", b"missing result:"), *CORE[:2], {CORE[2]}, 0)

    def test_private_output_is_not_projected(self):
        data = libtest(self.capture(PRIVATE, "arbitrary provider body", "panic payload"), *CORE[:2], {CORE[2]}, 0)
        self.assertNotIn(PRIVATE, json.dumps(data))
        self.assertNotIn("arbitrary provider body", json.dumps(data))
        self.assertNotIn("panic payload", json.dumps(data))

    def test_unknown_fields_and_out_of_bound_counts_fail_closed(self):
        for line in ("ASF_QA_DETAIL:unknown.marker=private", "ASF_QA_DETAIL:core.quota.extractions=90000",
                     "ASF_QA_DETAIL:core.profile.denied_outcome=policy_denied"):
            with self.subTest(line=line), self.assertRaises(PrivacyError):
                libtest(self.capture(line), *CORE[:2], {CORE[2]}, 0)

    def test_unknown_failure_is_classified_without_raw_payload(self):
        raw = self.capture(PRIVATE).replace(b" ... ok", b" ... FAILED").replace(
            b"ok. 1 passed; 0 failed", b"FAILED. 0 passed; 1 failed")
        report = libtest(raw, *CORE[:2], {CORE[2]}, 101)
        self.assertEqual(report["cases"][CORE[2]]["diagnostic"], "UNKNOWN")
        self.assertNotIn(PRIVATE, json.dumps(report))

    def test_wrong_test_identity_rejected(self):
        with self.assertRaises(PrivacyError):
            libtest(self.capture(), *CORE[:2], {d10.CORE_POLICY_TEST[2]}, 0)

    def test_executable_identity_ignores_descriptor_permission_synthesis_only(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "controlled.exe"
            payload = b"synthetic diagnostic executable identity fixture"
            path.write_bytes(payload)
            original = path.lstat()
            values = {name: getattr(original, name) for name in
                      ("st_dev", "st_ino", "st_size", "st_mode", "st_mtime_ns", "st_nlink")}
            if hasattr(original, "st_file_attributes"):
                values["st_file_attributes"] = original.st_file_attributes
            different_mode = SimpleNamespace(**{**values, "st_mode": values["st_mode"] ^ S_IEXEC})
            with patch.object(d10.os, "fstat", return_value=different_mode):
                self.assertEqual(d10.executable_digest(path), d10.digest(payload))
            wrong_inode = SimpleNamespace(**{**values, "st_ino": values["st_ino"] + 1})
            with patch.object(d10.os, "fstat", return_value=wrong_inode), self.assertRaises(PrivacyError):
                d10.executable_digest(path)

    def test_executable_identity_rejects_multiple_links_and_missing_file(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "original.exe"
            with self.assertRaises(FileNotFoundError):
                d10.executable_digest(path)
            path.write_bytes(b"synthetic diagnostic executable identity fixture")
            os.link(path, Path(tmp) / "alias.exe")
            with self.assertRaises(PrivacyError):
                d10.executable_digest(path)


class ProvenanceTests(unittest.TestCase):
    def test_invalid_trigger_is_blocked_without_echoing_input(self):
        head = "a" * 40
        env = {"GITHUB_REPOSITORY_ID": "1331414491", "GITHUB_EVENT_NAME": "push",
               "GITHUB_REF": d10.REF, "GITHUB_SHA": head, "GITHUB_JOB": "windows", "GITHUB_RUN_ATTEMPT": "1",
               "GITHUB_RUN_ID": "41"}
        self.assertEqual(d10.provenance(head, env)["source"], head)
        for key in env:
            with self.subTest(key=key), self.assertRaises(PrivacyError):
                d10.provenance(head, {**env, key: PRIVATE})

    def test_invalid_checkout_prevents_campaign(self):
        with patch.object(d10, "checkout", side_effect=PrivacyError(PRIVATE)), patch.object(d10, "campaign") as downstream:
            with redirect_stdout(io.StringIO()) as receipt:
                self.assertEqual(d10.main(), 1)
            downstream.assert_not_called()
            self.assertNotIn(PRIVATE, receipt.getvalue())

    def test_failed_native_privacy_preflight_prevents_campaign(self):
        with patch.object(d10, "checkout", return_value="a" * 40), patch.object(d10, "provenance", return_value={}), (
                patch.object(d10.os, "name", "nt")), patch.object(d10.platform, "machine", return_value="amd64"), (
                patch.object(d10, "runner_folder", return_value=None)), patch.object(d10, "Lane") as lane, (
                patch.object(d10, "campaign")) as downstream:
            lane.return_value.host.return_value = d10.row("native-target", "FAIL", "SCREENING_ERROR", exit_code=1)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(d10.main(), 1)
            downstream.assert_not_called()


if __name__ == "__main__":
    unittest.main()
