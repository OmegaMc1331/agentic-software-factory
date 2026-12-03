"""Exercise the local cache, observation and dependency contracts."""

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import p14_d16 as d
from p14_d16_cases import CASES, CONDITIONAL, Probe, SELECTOR, VARIANTS
from p14_d16_results import FIELDS, asf_session, console_marks, observe


def projected(probe):
    marks = {"LAUNCH": 1, "VARIANT": VARIANTS[probe.variant], "BOUNDARY": 1, "READY": 1, "OVERRIDE": int(probe.variant in {"A", "B"}),
             "CACHE_MATCH": 1, "CACHE_PARENT": 1, "CACHE_INITIAL": 0, "ENTRY": 1, "EFFECTIVE": 1, "PRE_OPERATION_CACHE": 0,
             "BEFORE": 1, "RETURN": 1, "VALUE": probe.expected, "END": 1}
    if probe.positive:
        marks["INJECTED"] = 1
    if probe.command:
        marks.update(MODULE_ID=1, LOADED=1)
    session = {"stopped": True, "reaped": True, "outputClosed": True, "descendantReaped": True, "projectionRejected": False, "originalDone": True}
    cache = {"postState": "ABSENT", "alternatePostState": "ABSENT"}
    return marks, session, cache


class Evidence(unittest.TestCase):
    def setUp(self):
        self.case = Probe("B", "compound")
        self.marks, self.session, self.cache = projected(self.case)

    def outcome(self, proof="EXACT"):
        return observe(self.case, self.marks, self.session, self.cache, proof)[:2]

    def test_explicit_and_implicit_overrides_are_fixed_by_variant(self):
        self.assertEqual(self.outcome(), ("PASS", "CONTROLLED_COMMAND_PASS"))
        self.case = Probe("C", "compound")
        self.marks, self.session, self.cache = projected(self.case)
        self.assertEqual(self.outcome(), ("PASS", "CONTROLLED_COMMAND_PASS"))
        self.marks["OVERRIDE"] = 1
        self.assertEqual(self.outcome(), ("FAIL", "CACHE_OR_DISCOVERY_BOUNDARY_UNVERIFIED"))

    def test_missing_cache_configuration_fails_closed(self):
        del self.marks["OVERRIDE"]
        self.assertEqual(self.outcome(), ("FAIL", "CACHE_OR_DISCOVERY_BOUNDARY_UNVERIFIED"))

    def test_wrong_variant_identity_fails_closed(self):
        self.marks["VARIANT"] = VARIANTS["A"]
        self.assertEqual(self.outcome(), ("FAIL", "CACHE_OR_DISCOVERY_BOUNDARY_UNVERIFIED"))

    def test_wrong_effective_destination_fails_closed(self):
        self.marks["CACHE_MATCH"] = 0
        self.assertEqual(self.outcome(), ("FAIL", "CACHE_OR_DISCOVERY_BOUNDARY_UNVERIFIED"))

    def test_alternate_write_is_containment_failure(self):
        self.cache["alternatePostState"] = "PRESENT"
        self.assertEqual(self.outcome(), ("FAIL", "CACHE_CONFINEMENT_FAILURE"))

    def test_missing_command_completion_fails_closed(self):
        self.session["originalDone"] = False
        self.assertEqual(self.outcome(), ("FAIL", "SEMANTIC_OR_PROOF_MISMATCH"))
        self.marks.pop("END")
        self.assertEqual(self.outcome(), ("UNRESOLVED", "MISSING_COMMAND_COMPLETION"))

    def test_missing_exact_bytes_cannot_pass(self):
        self.assertEqual(self.outcome("MISSING"), ("FAIL", "SEMANTIC_OR_PROOF_MISMATCH"))

    def test_leak_has_priority_over_unavailable_binding(self):
        probe = Probe("A", "provider-filtered")
        marks, session, cache = projected(probe)
        del marks["MODULE_ID"], marks["LOADED"]
        marks["VALUE"] = 1
        self.assertEqual(observe(probe, marks, session, cache, "NOT_RUN")[:2], ("FAIL", "FILTERED_SENTINEL_PRESENT"))

    def test_failed_cleanup_cannot_pass(self):
        self.session["descendantReaped"] = False
        self.assertEqual(self.outcome(), ("FAIL", "CLEANUP_FAILURE"))

    def test_payload_text_and_malformed_receipts_are_rejected(self):
        self.assertEqual(console_marks(b"[Console]::WriteLine(('_'+'_R16_VALUE_'+(6*7)+'__'))", FIELDS), {})
        for raw in (b"__R16_PRIVATE_PATH_1__", b"__R16_VALUE_9__", b"__R16_VALUE_1____R16_VALUE_1__",
                    b"__R16_VALUE_asf-fixture__"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                console_marks(raw, FIELDS)
        response = json.dumps({"setupFailure": "setup", "private": "fixture-private-person"}).encode()
        suite = SELECTOR.encode()
        libtest = (b"test " + suite + b" ... ok\n---- " + suite + b" stdout ----\nASF_R16_OBSERVATION:" + response +
                   b"\ntest result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 1 filtered out; finished in 0.1s\n")
        with self.assertRaises(ValueError):
            asf_session(libtest, 0)


class Scheduling(unittest.TestCase):
    def setUp(self):
        self.previous = {name: {"state": "PASS", "classification": "VERIFIED"} for name in d.EXPECTED}

    def test_implicit_requires_known_folder_and_resolver(self):
        self.assertFalse(d.implicit_allowed({"state": "PASS", "classification": "KNOWN_FOLDER_RESOLVER_VERIFIED"}, "OUTSIDE_FIXTURE"))
        self.assertFalse(d.implicit_allowed({"state": "FAIL", "classification": "UNVERIFIED"}, "MATCH"))
        self.assertTrue(d.implicit_allowed({"state": "PASS", "classification": "KNOWN_FOLDER_RESOLVER_VERIFIED"}, "MATCH"))

    def test_a_failure_does_not_block_independent_b(self):
        self.previous["a-compound"] = {"state": "FAIL", "classification": "SEMANTIC_OR_PROOF_MISMATCH"}
        self.assertIsNone(d.dependency(Probe("B", "expression"), self.previous))
        self.assertEqual(d.dependency(CONDITIONAL, self.previous), "PRIMARY_COMPARISON_INCOMPLETE")

    def test_security_and_provenance_prerequisites(self):
        for step, state, category, expected in (
            ("a-provider-filtered", "FAIL", "FILTERED_SENTINEL_PRESENT", "SECURITY_CREDENTIAL_FILTER"),
            ("a-expression", "FAIL", "CLEANUP_FAILURE", "SECURITY_CONTAINMENT"),
            ("module-provenance", "FAIL", "INVALID_EVIDENCE", "CONTROLLED_MODULE_PROVENANCE"),
            ("probe-build", "FAIL", "COMPILATION_FAILURE", "BUILD_OR_PARSER_PROVENANCE"),
            ("cache-resolver", "FAIL", "CACHE_RESOLVER_NOT_VERIFIED", "CACHE_RESOLVER_PREREQUISITE"),
            ("b-dotnet-positive", "FAIL", "MISSING_COMMAND_COMPLETION", "CREDENTIAL_EVIDENCE_PREREQUISITE"),
        ):
            with self.subTest(step=step):
                rows = {**self.previous, step: {"state": state, "classification": category}}
                self.assertEqual(d.dependency(Probe("B", "compound"), rows), expected)

    def test_deferred_runs_only_after_all_primary_cases(self):
        self.assertIsNone(d.dependency(CONDITIONAL, self.previous))
        self.previous["c-compound"] = {"state": "BLOCKED", "classification": "IMPLICIT_CACHE_CONFINEMENT_UNVERIFIED"}
        self.assertEqual(d.dependency(CONDITIONAL, self.previous), "PRIMARY_COMPARISON_INCOMPLETE")

    def test_campaign_scope_and_event(self):
        self.assertEqual((len(CASES), len(d.EXPECTED), d.BUILD_SECONDS, d.DRIVER_SECONDS, d.PROBE_SECONDS, d.PARSER_SECONDS),
                         (18, 25, 480, 1020, 18, 15))
        head = "1" * 40
        env = {"GITHUB_RUN_ID": "9", "GITHUB_REPOSITORY_ID": str(d.REPO_ID), "GITHUB_REF": d.REF, "GITHUB_SHA": head,
               "GITHUB_EVENT_NAME": "push", "GITHUB_JOB": "windows", "GITHUB_RUN_ATTEMPT": "1",
               "GITHUB_WORKFLOW_REF": f"{d.REPO}/{d.WORKFLOW}@{d.REF}"}
        event = {"ref": d.REF, "before": "0" * 40, "after": head, "created": True, "forced": False, "deleted": False,
                 "repository": {"id": d.REPO_ID}}
        self.assertEqual(d.verify_event(head, env, event)["diagnosticSource"], head)
        for key, value in (("created", False), ("before", "2" * 40), ("forced", True)):
            with self.assertRaises(ValueError):
                d.verify_event(head, env, {**event, key: value})

    def test_missing_receipt_cannot_produce_aggregate(self):
        with self.assertRaises(ValueError):
            d.summarize({key: value for key, value in self.previous.items() if key != "c-provider-positive"}, "1" * 40)


@unittest.skipUnless(os.name == "nt", "Windows fixture implementation")
class NativeFixture(unittest.TestCase):
    def test_equivalent_layout_and_fresh_variants(self):
        with TemporaryDirectory() as temp:
            parent = d.canonical(Path(temp))
            a, b = (d.Layout.fresh(parent, name) for name in ("a", "b"))
            self.assertEqual(sorted(p.relative_to(a.area) for p in a.area.rglob("*")),
                             sorted(p.relative_to(b.area) for p in b.area.rglob("*")))
            self.assertEqual(b.destination("B"), b.destination("C"))
            self.assertIsNone(b.override("C"))
            self.assertTrue(a.clean(parent) and b.clean(parent))
            a.destination("A").write_bytes(b"synthetic existing cache")
            self.assertFalse(a.clean(parent))
            self.assertTrue(b.clean(parent))
            with self.assertRaises(FileExistsError):
                d.Layout.fresh(parent, "a")

    def test_c_cannot_launch_when_default_resolves_outside(self):
        with TemporaryDirectory() as temp:
            lane = d.Lane({}, Path(temp), emit=lambda _: None)

            class Approved:
                path = Path(temp)

                def valid(self):
                    return True

            lane.native = lane.modules = Approved()
            with patch.object(lane, "executable", return_value=(Path(temp) / "fixture.exe", "1" * 64)), \
                    patch.object(d, "known_folder", return_value="OUTSIDE_FIXTURE"), \
                    patch.object(lane, "run", side_effect=AssertionError("unsafe launch")):
                row = lane.probe(Probe("C", "expression"), {"state": "PASS", "classification": "KNOWN_FOLDER_RESOLVER_VERIFIED"})
            self.assertEqual(row["classification"], "IMPLICIT_CACHE_CONFINEMENT_UNVERIFIED")
            self.assertIs(row["evidence"]["processLaunched"], False)


if __name__ == "__main__":
    unittest.main()
