"""Receipt, negative-provenance and independent scheduler contracts for D25."""

import json
from pathlib import Path, PurePosixPath
import unittest

import p14_d25 as driver
from p14_d25_observation import (CASE, CASES, PREFIX, REQUIRED_FIELDS, InvalidObservation, baseline_assertion,
                                 diagnostic_fields, inventory, test_result as reconcile, verified_observation)


def libtest(states):
    counts = [list(states.values()).count(value) for value in ("ok", "FAILED", "ignored")]
    joined = [f"running {len(states)} test{'s' if len(states) != 1 else ''}"]
    joined.extend(f"test {case} ... {verdict}" for case, verdict in states.items())
    joined.append(f"test result: {'FAILED' if counts[1] else 'ok'}. {counts[0]} passed; {counts[1]} failed; "
                  f"{counts[2]} ignored; 0 measured; {len(CASES) - len(states)} filtered out; finished in 1.99s")
    return "\n".join(joined).encode() + b"\n"


class Reconciliation(unittest.TestCase):
    def test_exact_discovery(self):
        cases = b"\n".join(case.encode() + b": test" for case in sorted(CASES))
        self.assertEqual(inventory(cases), sorted(CASES))
        with self.assertRaises(InvalidObservation):
            inventory(cases + b"\nextra: test")

    def test_complete_binary_and_exact_case(self):
        full = libtest(dict.fromkeys(CASES, "ok"))
        self.assertEqual(verified_observation(full, "q11-serial", 0)["passed"], 7)
        self.assertEqual(verified_observation(full, "q11-normal", 0)["passed"], 7)
        self.assertEqual(verified_observation(libtest({CASE: "ok"}), "q11-isolated", 0)["passed"], 1)

    def test_nonzero_and_truncation_are_distinct(self):
        transcript = libtest({CASE: "FAILED"})
        self.assertEqual(verified_observation(transcript, "q11-isolated", 101)["failedCases"], [CASE])
        for raw, status in ((transcript, 0), (transcript.split(b"test result:")[0], 101), (transcript + transcript, 101)):
            with self.subTest(status=status), self.assertRaises(InvalidObservation):
                verified_observation(raw, "q11-isolated", status)

    def test_ignored_is_visible(self):
        data = reconcile(libtest({CASE: "ignored"}), {CASE}, 0)
        self.assertEqual((data["passed"], data["ignored"]), (0, 1))

    def test_exact_inner_failure_reveals_only_fixed_identity(self):
        raw = (libtest({CASE: "FAILED"}) + b"thread 'safe_profile_handoff_retrieves_new_revision_without_rewriting_original_attempt' "
               b"(123) panicked at /private/context/memory_context.rs:545:5:\n" + b"arbitrary unapproved memory text\n")
        result = verified_observation(raw, "q11-inner", 101)
        self.assertEqual(result["firstAssertion"], {"id": "OriginalRevision", "sourceLine": 545, "sourceColumn": 5})
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn("unapproved", json.dumps(result))
        self.assertEqual(baseline_assertion(raw.replace(b"memory_context.rs", b"worker.rs"))["id"], "InnerAssertionUnavailable")

    def test_diagnostic_only_projects_fixed_fields(self):
        raw = libtest(dict.fromkeys(CASES, "ok") | {CASE: "FAILED"}) + PREFIX + b"first_assertion=ReplacementUsageRow\n" + PREFIX + b"fixture_child_exit=101\n"
        raw += b"private fixture panic text and /outside/path\n"
        data = verified_observation(raw, "d25-serial", 101)
        self.assertEqual(data["firstAssertion"], {"id": "ReplacementUsageRow"})
        self.assertEqual(data["observations"]["fixture_child_exit"], 101)
        self.assertNotIn("private", json.dumps(data))

    def test_unknown_duplicate_and_out_of_bound_fields_rejected(self):
        for value in (b"first_assertion=X", b"unknown_field=1", b"fixture_workspace=/a/b", b"worker_sessions=99999",
                      b"gate_released_ms=180001", b"a_arrived=2", b"a_arrived=1\n" + PREFIX + b"a_arrived=0"):
            with self.subTest(value=value), self.assertRaises(InvalidObservation):
                diagnostic_fields(PREFIX + value + b"\n")
        self.assertEqual(diagnostic_fields(b"user message " + PREFIX + b"a_arrived=1\n"), {})

    def test_success_requires_all_fields_progress_and_cleanup(self):
        fixture = {name: 0 for name in REQUIRED_FIELDS}
        fixture |= {"fixture_child_reaped": 1, "fixture_workspace": "removed", "child_supervision": "exited",
                    "handoff_request_state": "waiting", "persisted_handoff_state": "completed", "workflow_result": "returned",
                    "a_session_state": "success", "b_session_state": "success"}
        base = libtest(dict.fromkeys(CASES, "ok"))
        rows = [PREFIX + f"{key}={value}\n".encode() for key, value in fixture.items()]
        raw = base + b"".join(rows)
        self.assertEqual(verified_observation(raw, "d25-serial", 0)["passed"], 7)
        for bad in (base + b"".join(rows[1:]), raw.replace(b"fixture_workspace=removed", b"fixture_workspace=remains")):
            with self.assertRaises(InvalidObservation):
                verified_observation(bad, "d25-serial", 0)


class Scope(unittest.TestCase):
    def test_cargo_cold_identity_binding(self):
        source, target = Path("/source-q11"), Path("/target-q11")
        executable = target / "debug/deps/memory_context-abcdef1234567890"
        artifact = {"reason": "compiler-artifact", "target": {"name": "memory_context", "kind": ["test"],
                     "src_path": str(source / driver.TEST_PATH)}, "profile": {"test": True},
                    "fresh": False, "executable": str(executable)}

        def capture(row):
            return (json.dumps(row) + "\n" + json.dumps({"reason": "build-finished", "success": True})).encode()

        self.assertEqual(driver.cargo_executable(capture(artifact), source, target), executable)
        for data in (artifact | {"fresh": True}, artifact | {"executable": "/target-d25/debug/deps/" + executable.name},
                     artifact | {"target": artifact["target"] | {"src_path": "/source-d25/" + driver.TEST_PATH}}):
            with self.assertRaises(InvalidObservation):
                driver.cargo_executable(capture(data), source, target)

    def test_no_inherited_channels_in_direct_inner(self):
        cleaned = driver.inner_environment({"PATH": "trusted", "TMPDIR": "controlled", "GITHUB_ENV": "secret", "HOME": "ignored"})
        self.assertEqual(cleaned["ASF_MEMORY_FIXTURE_CHILD"], CASE)
        self.assertNotIn("GITHUB_ENV", cleaned)
        self.assertNotIn("HOME", cleaned)

    def test_only_exact_workspace_groups_are_admitted(self):
        temp = PurePosixPath("/owned/one-test")
        row = b"101 101 501 Sun Dec 6 12:30:01 2026 python3 /owned/one-test/.tmpG9xp/.factory/memory-agent.py worker\n"
        other = row.replace(b"/owned/one-test/", b"/owned/other-test/").replace(b"101", b"105")
        self.assertEqual(set(driver.owned_agents(row + other, temp, 501)), {101})
        with self.assertRaises(InvalidObservation):
            driver.owned_agents(row.replace(b"101 101", b"101 999"), temp, 501)

    def test_frozen_budget(self):
        self.assertEqual((len(driver.RECEIPTS), len(driver.RUNS)), (13, 5))
        self.assertEqual(sum(len(spec[2]) for spec in driver.RUNS.values()), 23)
        self.assertLess(sum(driver.BUDGET.values()), driver.TOTAL)
        self.assertEqual(driver.JOB_MINUTES * 60 - driver.TOTAL, 240)


class Scheduler(unittest.TestCase):
    def test_source_toolchain_and_source_specific_test_independence(self):
        class Fixture:
            parent = {}
            verify_source = prepare_toolchain = staticmethod(lambda _: None)

            def __init__(self, fails):
                self.rows, self.fails, self.reached = {}, fails, []

            def step(self, key, execute, depends=()):
                self.rows[key] = ("BLOCKED" if any(self.rows[need] != "PASS" for need in depends) else
                                  "FAIL" if key in self.fails else "PASS")
                if self.rows[key] == "PASS":
                    execute(0)

            def build(self, label, _):
                self.reached.append(label + "-build")

            discover_inventory = staticmethod(lambda *_: None)

            def run_case(self, mode, _):
                self.reached.append(mode)

        class Approved:
            runner_identity = staticmethod(lambda _: None)

        no_toolchain = Fixture({"toolchain"})
        driver.schedule(no_toolchain, Approved)
        self.assertEqual(no_toolchain.reached, [])
        for failed, expected in (("q11-build", "d25-serial"), ("d25-build", "q11-serial"), ("q11-isolated", "q11-normal")):
            fixture = Fixture({failed})
            driver.schedule(fixture, Approved)
            self.assertIn(expected, fixture.reached)
            self.assertNotIn(failed, fixture.reached)


if __name__ == "__main__":
    unittest.main()
