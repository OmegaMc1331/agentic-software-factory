import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import p14_d17 as d


def observation():
    return {
        "runtime": "5.1.26100.33822", "startup_ms": 320, "command_ms": 144,
        "queries": 1, "responses": 1, "binding": 1,
        **dict.fromkeys(d.OBS_TRUE_FIELDS, True),
    }


def receipt():
    return {
        **dict.fromkeys(d.TRUE_FIELDS, True),
        "native_sha256": "a" * 64, "engine_sha256": ["b" * 64, "c" * 64],
        "command_assemblies_sha256": ["d" * 64, "e" * 64], "verified_module_members": 5,
        "filtered": observation(), "positive": observation(),
    }


def raw(row):
    return b"ASF_R17_NATIVE:" + json.dumps(row).encode("ascii") + b"\n"


class Coverage(unittest.TestCase):
    def test_receipt_requires_actual_boolean_observations(self):
        baseline = receipt()
        self.assertEqual(d.native_receipt(raw(baseline)), baseline)
        for key in d.TRUE_FIELDS:
            row = baseline | {key: False}
            with self.subTest(key=key), self.assertRaises(ValueError):
                d.native_receipt(raw(row))
        for key in d.OBS_TRUE_FIELDS:
            row = copy.deepcopy(baseline)
            row["filtered"].pop(key)
            with self.subTest(key=key), self.assertRaises(ValueError):
                d.native_receipt(raw(row))

    def test_receipt_rejects_malformed_and_unrestricted_fields(self):
        baseline = receipt()
        invocations = [
            raw(baseline) * 2, b"derived-marker-in-input-only", raw(baseline)[:-3],
            raw(baseline | {"extra": "arbitrary private text"}),
            raw(baseline | {"native_sha256": "unrestricted text"}),
            raw(baseline | {"positive": observation() | {"runtime": "unrestricted/version/path"}}),
            raw(baseline | {"positive": observation() | {"queries": 5000}}),
            raw(baseline | {"positive": observation() | {"responses": 0}}),
            raw(baseline | {"positive": observation() | {"binding": True}}),
            raw(baseline | {"positive": observation() | {"binding": 0}}),
        ]
        for value in invocations:
            with self.assertRaises((ValueError, TypeError)):
                d.native_receipt(value)

    def test_aggregate_requires_exact_complete_matrix(self):
        rows = {step: {"state": "PASS"} for step in d.EXPECTED}
        rows[d.HISTORICAL] = {"state": "BLOCKED"}
        self.assertEqual((len(rows), d.summarize(rows)["pass"]), (22, 21))
        self.assertEqual(d.summarize(rows)["historicalAcceptance"], "BLOCKED")
        for omission in ("ide-library-serial", "ide-library-normal", "fresh-6", "contended-3", d.HISTORICAL):
            with self.assertRaises(ValueError):
                d.summarize({key: value for key, value in rows.items() if key != omission})
        for failure in ("release-api-isolation", "runtime-terminal", "process-supervision", "ide-library-normal"):
            self.assertEqual(d.summarize(rows | {failure: {"state": "FAIL"}})["result"], "FAIL")
        with self.assertRaises(ValueError):
            d.summarize(rows | {d.HISTORICAL: {"state": "PASS"}})

    def test_build_output_must_be_exact_target_and_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory).resolve()
            binary = target / "fixture.rmeta"
            binary.write_bytes(b"fixture")
            event = {
                "reason": "compiler-artifact", "profile": {"test": False}, "filenames": [str(binary)],
                "target": {"name": "factory_ide", "src_path": str(d.ROOT / d.TESTS["factory_ide"])},
            }
            self.assertEqual(d.cargo_outputs(json.dumps(event).encode(), target, True)["factory_ide"][0], binary)
            event["profile"]["test"] = True
            with self.assertRaises(ValueError):
                d.cargo_outputs(json.dumps(event).encode(), target, True)

    def test_failed_build_and_security_block_consumers(self):
        lane = d.Lane(None, {}, None)
        with patch.object(lane, "row") as row:
            lane.schedule("fresh-1", {}, "factory_ide", native=True)
            row.assert_called_once_with("fresh-1", "BLOCKED", "TEST_BUILD_PREREQUISITE")
        lane.rows["ide-library-serial"] = {"classification": "CREDENTIAL_LEAK"}
        with patch.object(lane, "row") as row:
            lane.schedule("fresh-2", {"factory_ide": object()}, "factory_ide", native=True)
            row.assert_called_once_with("fresh-2", "BLOCKED", "CREDENTIAL_SECURITY_PREREQUISITE")


class Trigger(unittest.TestCase):
    def test_only_first_branch_creation_event_is_eligible(self):
        env = {
            "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "push", "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_REF": d.REF, "GITHUB_REPOSITORY": d.REPO, "GITHUB_SHA": "a" * 40,
        }
        event = {"ref": d.REF, "created": True, "deleted": False, "forced": False, "before": "0" * 40,
                 "after": env["GITHUB_SHA"], "repository": {"id": d.REPOSITORY_ID}}
        self.assertTrue(d.event_eligible(event, env))
        for changes in ({"created": False}, {"forced": True}, {"deleted": True}, {"before": "a" * 40},
                        {"after": "b" * 40}, {"repository": {"id": 0}}, {"ref": "refs/heads/main"}):
            self.assertFalse(d.event_eligible(event | changes, env))
        for changes in ({"GITHUB_EVENT_NAME": "workflow_dispatch"}, {"GITHUB_RUN_ATTEMPT": "2"},
                        {"GITHUB_REPOSITORY": "unapproved/project"}, {"GITHUB_REF": "refs/heads/main"}):
            self.assertFalse(d.event_eligible(event, env | changes))

    def test_single_standard_read_only_bounded_job(self):
        definition = (d.ROOT / ".github/workflows/p14-d17.yml").read_text(encoding="utf-8")
        self.assertIn("branches: [codex/v2-p14-d17-diagnostics]", definition)
        self.assertIn("github.event.created && github.run_attempt == 1", definition)
        self.assertEqual(definition.count("runs-on:"), 1)
        self.assertIn("runs-on: windows-2025", definition)
        self.assertIn("timeout-minutes: 30", definition)
        self.assertIn("contents: read", definition)
        self.assertIn("persist-credentials: false", definition)
        self.assertNotRegex(definition, "artifact|actions/cache|workflow_dispatch|workflow_call|pull_request|self-hosted|write:")
        self.assertEqual((d.DRIVER_SECONDS, d.BUILD_SECONDS, d.RELEASE_SECONDS, d.REPLAY_SECONDS), (1620, 540, 360, 48))
        ci = (d.ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        release = (d.ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("branches: [main, codex/v2-p14-release-qualification]", ci)
        self.assertNotIn("p14-d17", ci + release)


if __name__ == "__main__":
    unittest.main()
