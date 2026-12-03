from collections import Counter
from contextlib import nullcontext, redirect_stdout
import copy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import p14_d18 as d
from ci_capture import RUNNER_CHANNELS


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
        definition = (d.ROOT / ".github/workflows/p14-d18.yml").read_text(encoding="utf-8")
        self.assertIn("branches: [codex/v2-p14-d18-diagnostics]", definition)
        self.assertIn("github.repository_id == '1331414491' && github.event.created && github.run_attempt == 1", definition)
        self.assertEqual(definition.count("runs-on:"), 1)
        self.assertIn("runs-on: windows-2025", definition)
        self.assertIn("timeout-minutes: 30", definition)
        self.assertIn("contents: read", definition)
        self.assertIn("persist-credentials: false", definition)
        self.assertNotRegex(definition, "artifact|actions/cache|workflow_dispatch|workflow_call|pull_request|self-hosted|write:")
        deadlines = (d.DRIVER_SECONDS, d.BUILD_SECONDS, d.RELEASE_SECONDS, d.API_SECONDS,
                     d.SUITE_SECONDS, d.SERVICES_SECONDS, d.REPLAY_SECONDS, d.CONTROL_SECONDS)
        self.assertEqual(deadlines, (1620, 540, 360, 12, 55, 30, 48, 65))
        ci = (d.ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        release = (d.ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("branches: [main, codex/v2-p14-release-qualification]", ci)
        self.assertNotIn("p14-d18", ci + release)


@unittest.skipUnless(sys.platform == "win32", "Requires native Windows environment and executable")
class WindowsRunner(unittest.TestCase):
    def setUp(self):
        import winreg

        self.registry = {"EditionID": "ServerDatacenter", "CurrentBuildNumber": "26100", "UBR": 33828}
        self.enterContext(patch.object(winreg, "OpenKey", return_value=nullcontext()))
        self.enterContext(patch.object(winreg, "QueryValueEx", side_effect=lambda _, key: (self.registry[key], None)))
        self.runner_env = {"IMAGEOS": "win25-vs2026", "IMAGEVERSION": "20261123.321.1",
                           "RUNNER_VERSION": "2.338.2", "SYSTEMROOT": os.environ["SYSTEMROOT"]}
        self.lane = d.Lane(None, d.child_environment(dict(os.environ)), None)

    def assert_rejection(self, category, env):
        lane = d.Lane(None, self.lane.env, None)
        with redirect_stdout(io.StringIO()) as output:
            lane.process("runner", lane.runner, env)
        self.assertEqual(json.loads(output.getvalue()), {
            "kind": "receipt", "step": "runner", "state": "FAIL", "classification": category,
            "exit": None, "seconds": None, "evidence": None,
        })

    def test_native_windows_environment_dictionary_behavior(self):
        key = "Asf_D18_Env_Case_Test"
        previous = os.environ.get(key)
        try:
            os.environ[key] = "d18-unit-fixture"
            snapshot = dict(os.environ)
            self.assertEqual(os.environ[key.lower()], "d18-unit-fixture")
            self.assertEqual(snapshot[key.upper()], "d18-unit-fixture")
            self.assertFalse(key in snapshot or key.lower() in snapshot)
        finally:
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous

    def test_original_mixed_case_and_partial_fix_miss_required_keys(self):
        snapshot = self.runner_env
        image, version = (snapshot.get(key, "") for key in ("ImageOS", "ImageVersion"))
        self.assertEqual((image, version), ("", ""))
        self.assertTrue(all(snapshot.get(key) for key in ("IMAGEOS", "IMAGEVERSION")))
        with self.assertRaises(KeyError):
            Path(snapshot["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"

    def test_actual_runner_prerequisite_verifies_native_executable(self):
        actual = self.lane.runner(self.runner_env)
        expected_shell = Path(self.runner_env["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        self.assertEqual(actual["nativeShellSha256"], d.digest(expected_shell))
        self.assertEqual((actual["edition"], actual["build"], actual["image"], actual["revision"], actual["runnerVersion"]),
                         ("ServerDatacenter", "26100.33828", "win25-vs2026", "20261123.321.1", "2.338.2"))
        self.assertEqual((actual["architecture"], actual["label"]), ("AMD64", "windows-2025"))
        self.assertTrue(actual["rustc"].startswith("rustc 1.99.1 "))

    def test_runner_version_is_optional_and_validated_when_present(self):
        env = self.runner_env.copy()
        env.pop("RUNNER_VERSION")
        for optional in (env, env | {"RUNNER_VERSION": ""}):
            self.assertIsNone(self.lane.runner(optional)["runnerVersion"])
        self.assert_rejection("RUNNER_VERSION_INVALID", env | {"RUNNER_VERSION": "unrecognized"})

    def test_missing_required_runner_environment_values(self):
        for key, category in (("IMAGEOS", "RUNNER_IMAGE_MISSING"), ("IMAGEVERSION", "RUNNER_REVISION_MISSING"),
                              ("SYSTEMROOT", "SYSTEM_ROOT_MISSING")):
            with self.subTest(key=key):
                env = self.runner_env.copy()
                env.pop(key)
                self.assert_rejection(category, env)
                self.assert_rejection(category, env | {key: ""})

    def test_invalid_runner_identity_platform_and_registry(self):
        self.assert_rejection("RUNNER_IMAGE_INVALID", self.runner_env | {"IMAGEOS": "unsupported"})
        self.assert_rejection("RUNNER_REVISION_INVALID", self.runner_env | {"IMAGEVERSION": "unsupported"})
        with patch.object(d.platform, "machine", return_value="ARM64"):
            self.assert_rejection("RUNNER_PLATFORM_REJECTED", self.runner_env)
        with patch.dict(self.registry, {"EditionID": "Core"}):
            self.assert_rejection("RUNNER_EDITION_REJECTED", self.runner_env)
        with patch.dict(self.registry, {"CurrentBuildNumber": "unsupported"}):
            self.assert_rejection("RUNNER_BUILD_REJECTED", self.runner_env)
        import winreg

        with patch.object(winreg, "OpenKey", side_effect=OSError("private registry test diagnostic")):
            self.assert_rejection("RUNNER_REGISTRY_REJECTED", self.runner_env)

    def test_invalid_or_unavailable_rust_identity(self):
        with patch.object(d.subprocess, "run", return_value=SimpleNamespace(stdout=b"rustc 0.0.0")):
            self.assert_rejection("TOOLCHAIN_IDENTITY_REJECTED", self.runner_env)
        with patch.object(d.subprocess, "run", side_effect=OSError("private subprocess test diagnostic")):
            self.assert_rejection("TOOLCHAIN_IDENTITY_REJECTED", self.runner_env)

    def test_missing_or_empty_native_executable(self):
        with tempfile.TemporaryDirectory() as directory:
            env = self.runner_env | {"SYSTEMROOT": directory}
            self.assert_rejection("NATIVE_SHELL_IDENTITY_REJECTED", env)
            shell = Path(directory) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            shell.parent.mkdir(parents=True)
            shell.touch()
            self.assert_rejection("NATIVE_SHELL_IDENTITY_REJECTED", env)

    def test_scheduler_reaches_both_builds_and_all_receipts(self):
        overlap = Barrier(3, timeout=3)

        def fake_build(release):
            step = "release-check" if release else "locked-test-build"
            self.lane.row(step, "PASS", "TEST_DOUBLE")
            return dict.fromkeys(("factory_ide",) if release else d.TESTS, object())

        def fake_test(step, artifact, selectors=(), **options):
            if step in d.CONTENTION:
                overlap.wait()
            return "PASS", "TEST_DOUBLE", None, {}

        with (patch.object(self.lane, "source", return_value={"source": d.CANDIDATE}),
              patch.object(self.lane, "build", side_effect=fake_build) as builds,
              patch.object(self.lane, "release_api", return_value={}) as api,
              patch.object(self.lane, "tests", side_effect=fake_test) as tests,
              redirect_stdout(io.StringIO())):
            aggregate = self.lane.execute(self.runner_env)
        self.assertEqual(builds.call_args_list, [call(False), call(True)])
        api.assert_called_once()
        self.assertEqual(tuple(self.lane.rows), d.EXPECTED)
        self.assertEqual(Counter(row["state"] for row in self.lane.rows.values()), {"PASS": 21, "BLOCKED": 1})
        self.assertEqual((aggregate["result"], aggregate["pass"], aggregate["historicalAcceptance"]), ("PASS", 21, "BLOCKED"))
        invocations = {item.args[0]: item for item in tests.call_args_list}
        self.assertEqual(len(invocations), 16)
        for step in (*d.FRESH, *d.CONTENTION):
            self.assertEqual(invocations[step].args[2], (d.NATIVE,))
            self.assertTrue(invocations[step].kwargs["native"])
        for target in ("library", "services"):
            self.assertTrue(invocations[f"ide-{target}-serial"].kwargs["serial"])
            self.assertFalse(invocations[f"ide-{target}-normal"].kwargs["serial"])
        self.assertEqual(invocations["runtime-terminal"].args[2], d.RUNTIME_TESTS)

    def test_scheduler_blocks_both_builds_on_source_or_runner_rejection(self):
        for first_failure in ("source", "runner"):
            with self.subTest(first_failure=first_failure):
                lane = d.Lane(None, self.lane.env, None)
                env = self.runner_env if first_failure == "source" else self.runner_env | {"IMAGEOS": "unsupported"}
                error = ValueError("private source test diagnostic") if first_failure == "source" else None
                with (patch.object(lane, "source", return_value={}, side_effect=error),
                      patch.object(lane, "build") as builds, patch.object(lane, "tests") as tests,
                      redirect_stdout(io.StringIO())):
                    aggregate = lane.execute(env)
                builds.assert_not_called()
                tests.assert_not_called()
                self.assertEqual(tuple(lane.rows), d.EXPECTED)
                self.assertEqual(lane.rows[first_failure]["state"], "FAIL")
                self.assertTrue(all(lane.rows[step]["classification"] == "SOURCE_OR_RUNNER_PREREQUISITE"
                                    for step in ("locked-test-build", "release-check")))
                self.assertEqual(aggregate["result"], "FAIL")
                self.assertEqual(Counter(row["state"] for row in lane.rows.values()), {"PASS": 1, "FAIL": 1, "BLOCKED": 20})


class EnvironmentFiltering(unittest.TestCase):
    def test_prohibited_channels_are_removed_case_insensitively(self):
        permitted = {"IMAGEOS": "win25", "IMAGEVERSION": "20261123.321.1", "Path": "fixture"}
        prohibited = {variant: "synthetic-channel-test" for key in RUNNER_CHANNELS
                      for variant in (key, key.lower(), key.title())}
        original = permitted | prohibited
        self.assertEqual(d.child_environment(original), permitted)
        self.assertEqual(original, permitted | prohibited)


if __name__ == "__main__":
    unittest.main()
