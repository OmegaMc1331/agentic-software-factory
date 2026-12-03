"""Contract tests for D14 selection, privacy and verified execution."""

from dataclasses import replace
import unittest

import p14_d14 as d
from p14_d14_cases import BY_NAME, mark
from p14_d14_results import console_marks, observation

HEAD = "a" * 40
HASH = "b" * 64
PRODUCT_HASH = "c" * 64
SHELL_HASH = "d" * 64
SESSION = {"stopped": True, "reaped": True, "outputClosed": True, "parentSentinel": True}
START = {"ENTRY": 1, "BEFORE": 1}
RETURN = {**START, "RETURN": 1}
DONE = {**RETURN, "VALUE": 1, "END": 1}


def row(name, state="PASS", classification="RETURNED_SUCCESS", evidence=None, code=0):
    return {"step": name, "state": state, "classification": classification, "evidence": evidence or {}, "exit": code}


def event():
    env = {"GITHUB_RUN_ID": "123", "GITHUB_REPOSITORY_ID": str(d.REPO_ID), "GITHUB_REF": d.REF,
           "GITHUB_SHA": HEAD, "GITHUB_EVENT_NAME": "push", "GITHUB_JOB": "windows", "GITHUB_RUN_ATTEMPT": "1",
           "GITHUB_WORKFLOW_REF": f"{d.REPO}/{d.WORKFLOW}@{d.REF}"}
    return env, {"ref": d.REF, "before": "0" * 40, "after": HEAD, "created": True, "forced": False, "deleted": False,
                 "repository": {"id": d.REPO_ID}}


def nominal_receipts():
    def case(probe):
        evidence = {"operation": probe.operation, "command": probe.command, "mode": probe.mode, "variant": probe.variant,
                    "session": SESSION.copy(), "nativePowerShellSha256": SHELL_HASH, "sourceCommit": HEAD, "binarySha256": HASH,
                    "entered": True, "operationAboutToExecute": True, "operationReturned": True, "semanticObserved": True,
                    "endObserved": True, "positiveInjected": probe.positive, "semanticValue": probe.expected,
                    "fileProof": "EXACT" if probe.file_proof else "NOT_RUN"}
        if probe.variant == "trusted":
            evidence["importIdentity"] = True
        if probe.variant == "inventory":
            evidence.update(loadedBefore=0, loadedAfter=1)
        if probe.operation == "environment":
            evidence.update(discoverySafe=True, cacheWritable=True)
        return row(probe.name, classification="RETURNED_SUCCESS" if probe.expected else "RETURNED_EXPECTED_FALSE", evidence=evidence)

    builds = [row(build.step, evidence={"sourceCommit": source, "suite": build.package + "/" + build.test, "profile": "debug",
                                      "binarySha256": digest, "testSourceSha256": HASH})
              for build, source, digest in ((d.BASELINE, d.PRODUCT, PRODUCT_HASH), (d.ASF, HEAD, HASH))]
    rows = [row("native-host", evidence={"nativePowerShellSha256": SHELL_HASH}), *builds, row("marker-parser"), *map(case, d.BASE)]
    selected = d.optional_probes({entry["step"]: entry for entry in rows})
    rows.extend(case(selected[name]) if name in selected else row(name, "NOT_NEEDED", "CONDITION_NOT_MET", code=None) for name in d.OPTIONAL)
    rows.append(row("original-acceptance", classification="ORIGINAL_ACCEPTANCE", evidence={
        "sourceCommit": d.PRODUCT, "binarySha256": PRODUCT_HASH, "test": d.ORIGINAL, "observations": {"ide.ps.parent_sentinel": 1},
    }))
    return rows


class ProjectionTests(unittest.TestCase):
    def test_only_derived_fixed_markers_count(self):
        self.assertEqual(console_marks(mark("ENTRY").encode(), d.FIELDS), {})
        self.assertEqual(console_marks(b"__R14_ENTRY_1__\r\n", d.FIELDS), {"ENTRY": 1})

    def test_raw_child_output_is_not_admitted(self):
        private_path = b"\\".join((b"C:", b"Users", b"fixture", b"private.ps1"))
        raw = b"unreviewed transcript\n" + private_path + b"\n__R14_ENTRY_1__"
        self.assertEqual(console_marks(raw, d.FIELDS), {"ENTRY": 1})

    def test_rejects_unknown_malformed_and_sensitive_fields(self):
        for raw in (b"__R14_PATH_1__", b"__R14_ENTRY_0__", b"__R14_VALUE_3__", b"__R14_PRIVATEPATH__",
                    b"__R14_ERROR_synthetic-private-value__", b"__R14_ENTRY_1____R14_ENTRY_1__"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                console_marks(raw, d.FIELDS)

    def test_entered_no_return_is_not_a_credential_result(self):
        state, reason, proof = observation(BY_NAME["provider-filtered"], START, SESSION, "NOT_RUN", 0)
        self.assertEqual((state, reason, proof["credential"]), ("UNRESOLVED", "ENTERED_NO_RETURN", "RESULT_UNAVAILABLE"))

    def test_missing_entry_is_not_a_provider_timeout(self):
        state, reason, proof = observation(BY_NAME["provider-filtered"], {}, SESSION, "NOT_RUN", 0)
        self.assertEqual((state, reason, proof["credential"]), ("UNRESOLVED", "ENTRY_NOT_OBSERVED", "CHECK_NOT_EXECUTED"))

    def test_actual_false_credential_result_is_a_successful_control(self):
        state, reason, proof = observation(BY_NAME["provider-filtered"], {**DONE, "VALUE": 0}, SESSION, "NOT_RUN", 0)
        self.assertEqual((state, reason, proof["credential"]), ("PASS", "RETURNED_EXPECTED_FALSE", "ABSENT"))

    def test_leak_fails_and_blocks_dependents(self):
        state, reason, _ = observation(BY_NAME["dotnet-filtered"], DONE, SESSION, "NOT_RUN", 0)
        self.assertEqual((state, reason), ("FAIL", "FILTERED_SENTINEL_PRESENT"))
        self.assertTrue(d.security_blocked([row("dotnet-filtered", state, reason)]))

    def test_missing_child_injection_cannot_pass(self):
        with self.assertRaises(ValueError):
            observation(BY_NAME["dotnet-positive"], DONE, SESSION, "NOT_RUN", 0)

    def test_controlled_injection_requires_actual_present_result(self):
        outcome = observation(BY_NAME["provider-positive"], {**DONE, "INJECTED": 1, "VALUE": 0}, SESSION, "NOT_RUN", 0)
        self.assertEqual(outcome[:2], ("FAIL", "SEMANTIC_MISMATCH"))

    def test_typed_error_is_distinct_from_no_return(self):
        outcome = observation(BY_NAME["lookup-test-path"], {**START, "ERROR": 1, "END": 1}, SESSION, "NOT_RUN", 0)
        self.assertEqual(outcome[:2], ("FAIL", "RETURNED_TYPED_ERROR"))
        self.assertEqual(outcome[2]["exception"], "COMMAND_NOT_FOUND")

    def test_import_must_return_with_trusted_identity(self):
        probe = BY_NAME["trusted-management"]
        waiting = observation(probe, {"ENTRY": 1, "IMPORT_BEGIN": 1}, SESSION, "NOT_RUN", 0)
        self.assertEqual(waiting[:2], ("UNRESOLVED", "ENTERED_NO_RETURN"))
        self.assertFalse(waiting[2]["operationAboutToExecute"])
        with self.assertRaises(ValueError):
            observation(probe, DONE, SESSION, "NOT_RUN", 0)

    def test_independent_bytes_do_not_replace_shell_result(self):
        probe = BY_NAME["cmdlet-file-write"]
        self.assertEqual(observation(probe, START, SESSION, "EXACT", 0)[:2], ("UNRESOLVED", "ENTERED_NO_RETURN"))
        self.assertEqual(observation(probe, DONE, SESSION, "MISSING", 0)[:2], ("FAIL", "SEMANTIC_MISMATCH"))

    def test_impossible_phase_sequence_is_rejected(self):
        with self.assertRaises(ValueError):
            observation(BY_NAME["asf-expression"], {"VALUE": 1, "END": 1}, SESSION, "NOT_RUN", 0)

    def test_cleanup_is_required_with_successful_operation(self):
        outcome = observation(BY_NAME["asf-expression"], DONE, {**SESSION, "reaped": False}, "NOT_RUN", 0)
        self.assertEqual(outcome[:2], ("FAIL", "CLEANUP_FAILURE"))


class CoverageTests(unittest.TestCase):
    def test_only_created_exact_first_attempt_push(self):
        env, data = event()
        self.assertEqual(d.verify_event(HEAD, env, data)["runId"], 123)
        for key, value in (("after", "0" * 40), ("before", HEAD), ("deleted", True), ("created", "true"), ("forced", True)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                d.verify_event(HEAD, env, {**data, key: value})
        for key, value in (("GITHUB_RUN_ATTEMPT", "2"), ("GITHUB_EVENT_NAME", "workflow_dispatch"), ("GITHUB_REPOSITORY_ID", "1331414492")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                d.verify_event(HEAD, {**env, key: value}, data)

    def test_conditional_pair_changes_one_input_at_a_time(self):
        rows = {r["step"]: r for r in nominal_receipts() if r["step"] not in d.OPTIONAL}
        rows["lookup-select-object"].update(state="UNRESOLVED", classification="ENTERED_NO_RETURN")
        rows["cmdlet-file-write"].update(state="UNRESOLVED", classification="ENTERED_NO_RETURN")
        rows["cmdlet-file-read"].update(state="FAIL", classification="RETURNED_TYPED_ERROR")
        control = BY_NAME["lookup-select-object"]
        variants = d.optional_probes(rows)
        self.assertEqual(variants["system-search"], replace(control, name="system-search", variant="system-search"))
        self.assertEqual(variants["ordinary-counterpart"], replace(control, name="ordinary-counterpart", mode="ordinary"))
        self.assertEqual(variants["trusted-file-write"].command, "Set-Content")
        self.assertEqual(variants["trusted-file-read"].command, "Get-Content")
        self.assertNotIn("cache-override", variants)
        rows["ordinary-counterpart"] = row("ordinary-counterpart", "UNRESOLVED", "ENTERED_NO_RETURN")
        self.assertEqual(d.optional_probes(rows)["cache-override"],
                         replace(control, name="cache-override", mode="ordinary", variant="cache-override"))

    def test_provider_counterpart_is_independent_of_interactive_timeout(self):
        rows = {r["step"]: r for r in nominal_receipts()}
        rows["provider-filtered"].update(state="UNRESOLVED", classification="ENTERED_NO_RETURN")
        rows["ordinary-provider"].update(state="UNRESOLVED", classification="ENTERED_NO_RETURN")
        variants = d.optional_probes(rows)
        self.assertNotIn("ordinary-counterpart", variants)
        self.assertEqual(variants["cache-override"].command, "Test-Path")

    def test_native_frozen_reachability_and_inventory(self):
        self.assertEqual(len(d.EXPECTED), 34)
        self.assertEqual(len(set(d.EXPECTED)), 34)
        self.assertIn("original-acceptance", d.EXPECTED)
        self.assertEqual(d.summarize(nominal_receipts(), HEAD)["aggregate"], "PASS")
        self.assertLessEqual(sum(build.seconds for build in d.BUILDS) +
                             (len(d.BASE) + len(d.OPTIONAL)) * d.PROBE_SECONDS + d.ORIGINAL_SECONDS + 15,
                             d.DRIVER_SECONDS)

    def test_missing_independent_case_fails_closed(self):
        for missing in ("trusted-management", "ordinary-provider", "provider-positive", "original-acceptance"):
            self.assertEqual(d.summarize([r for r in nominal_receipts() if r["step"] != missing], HEAD)["aggregate"], "FAIL")

    def test_execution_receipt_cannot_use_unverified_binary(self):
        for target in ("original-acceptance", "provider-filtered"):
            rows = nominal_receipts()
            next(r for r in rows if r["step"] == target)["evidence"]["binarySha256"] = "0" * 64
            self.assertEqual(d.summarize(rows, HEAD)["investigation"], "INCOMPLETE")

    def test_cannot_bypass_a_selected_conditional(self):
        rows = nominal_receipts()
        next(r for r in rows if r["step"] == "auto-management").update(state="NOT_NEEDED", code=None, evidence={})
        self.assertEqual(d.summarize(rows, HEAD)["aggregate"], "FAIL")

    def test_valid_failed_original_keeps_investigation_and_acceptance_distinct(self):
        rows = nominal_receipts()
        rows[-1].update(state="FAIL", exit=101)
        self.assertEqual(d.summarize(rows, HEAD), {"investigation": "COMPLETE", "acceptance": "FAIL",
                                                  "controls": "PASS", "aggregate": "FAIL"})

    def test_rejected_discovery_cannot_yield_an_aggregate_pass(self):
        rows = nominal_receipts()
        next(r for r in rows if r["step"] == "environment")["evidence"]["discoverySafe"] = False
        self.assertEqual(d.summarize(rows, HEAD)["aggregate"], "FAIL")

    def test_changed_checkout_or_host_identity_cannot_pass(self):
        rows = nominal_receipts()
        next(r for r in rows if r["step"] == "ordinary-provider")["evidence"]["nativePowerShellSha256"] = HASH
        self.assertEqual(d.summarize(rows, HEAD)["aggregate"], "FAIL")


if __name__ == "__main__":
    unittest.main()
