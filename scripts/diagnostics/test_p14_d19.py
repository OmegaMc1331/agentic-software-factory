from collections import Counter
from contextlib import nullcontext, redirect_stdout
import copy
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import p14_d19 as d
import p14_d19_toolchain as t
from ci_capture import Captured, RUNNER_CHANNELS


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


def compiler_output(version=t.VERSION, host=t.HOST):
    return (f"rustc {version} (58cf8f9c3 2026-10-13)\nbinary: rustc\n"
            "commit-hash: 58cf8f9c35b355199727627d07ae34a4e2846d67\ncommit-date: 2026-10-13\n"
            f"host: {host}\nrelease: {version}\nLLVM version: 23.1.1\n").encode("ascii")


def native_fixture(path, seed):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = bytearray(80)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 60, 64)
    data[64:70] = b"PE\0\0\x64\x86"
    path.write_bytes(data + seed.encode("ascii"))


def api_errors():
    return [{"level": "error", "code": {"code": code}, "message": f"expected {symbol}",
             "spans": [{"is_primary": True, "line_start": index}]}
            for index, code, symbol in ((1, "E0432", "native_acceptance"), (2, "E0432", "HermeticPowerShell"),
                                        (2, "E0603", "TerminalLaunch"), (3, "E0624", "start_terminal_inner"))]


EXPECTED_PRIVATE_API = {"fixtureModule": "E0432", "hermeticVariant": "E0432", "launchEnum": "E0603", "launchHelper": "E0624"}


def diagnostic_lines(records):
    return b"\n".join(json.dumps(item).encode("ascii") for item in records)


def installed_toolchain_only():
    actual = t.run_owned

    def run(argv, **kwargs):
        if list(argv[1:3]) == ["toolchain", "install"]:
            raise AssertionError("Local installed-toolchain checks may not provision")
        return actual(argv, **kwargs)

    return patch.object(t, "run_owned", side_effect=run)


class ToolchainFixture:
    def __init__(self, base, *, warm=False):
        self.base = base
        self.work = base / "work"
        self.work.mkdir(parents=True)
        self.profile = base / "approved-profile"
        self.rustup = self.profile / ".cargo" / "bin" / "rustup.exe"
        native_fixture(self.rustup, "rustup")
        self.existing_home = self.profile / ".rustup"
        self.disposable_home = self.work / "rustup"
        self.installed = (self.existing_home if warm else self.disposable_home) / "toolchains" / t.PIN
        self.bin = self.installed / "bin"
        self.replacement_bin = self.disposable_home / "toolchains" / t.PIN / "bin"
        self.environment = {"USERPROFILE": str(self.profile), "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")}
        self.calls = []
        self.faults = {}
        self.components = t.COMPONENTS
        self.existing_components = t.COMPONENTS
        self.compiler = compiler_output()
        self.cargo = b"cargo 1.99.1 (5f94df478 2026-08-27)\n"
        self.install_files = True
        self.rustc_selection = None
        if warm:
            self.make_toolchain(self.bin, "existing")

    def make_toolchain(self, folder, origin):
        for name in ("cargo", "rustc", "cargo-clippy", "clippy-driver", "cargo-fmt", "rustfmt"):
            native_fixture(folder / (name + ".exe"), f"{origin}-{name}")

    def remove_existing_clippy(self):
        self.existing_components = tuple(name for name in t.COMPONENTS if name != "clippy")
        for name in ("cargo-clippy.exe", "clippy-driver.exe"):
            (self.bin / name).unlink()

    def capture(self, argv, *, cwd, environment, timeout):
        args = tuple(map(str, argv))
        self.calls.append((args, dict(environment), timeout))
        executable, *command = args
        home = Path(environment["RUSTUP_HOME"])
        if home not in (self.existing_home, self.disposable_home):
            raise AssertionError("Unexpected Rustup home")
        selected_bin = home / "toolchains" / t.PIN / "bin"
        if command == ["--version"] and executable == str(self.rustup):
            step, result = "rustup-version", b"rustup 1.29.3 (edbc831ce 2026-11-02)\n"
        elif command[:2] == ["toolchain", "install"]:
            step, result = "provision", b"private fixture download output"
            if home != self.disposable_home:
                raise AssertionError("Fixture attempted to repair the existing installation")
            if step not in self.faults and self.install_files:
                self.make_toolchain(self.replacement_bin, "replacement")
        elif command[:2] == ["component", "list"]:
            components = self.existing_components if home == self.existing_home else self.components
            step, result = "components", "\n".join(f"{name}-{t.HOST}" for name in components).encode("ascii")
        elif command[:1] == ["which"]:
            name = command[-1]
            location = (self.rustc_selection or selected_bin / "rustc.exe") if name == "rustc" else selected_bin / "cargo.exe"
            step, result = "select-" + name, (str(location) + "\n").encode("utf-8")
        elif executable == str(selected_bin / "rustc.exe") and command == ["-vV"]:
            step, result = "rustc-identity", self.compiler
        elif executable == str(selected_bin / "cargo.exe") and command == ["--version"]:
            step, result = "cargo-identity", self.cargo
        else:
            raise AssertionError("Unexpected synthetic tool invocation")
        return self.faults.get(step, t.ProcessObservation(0, 0.01, None, "TREE_REAPED")), result

    def toolchain(self):
        return t.Toolchain(self.work, self.environment)

    def prepare(self):
        toolchain = self.toolchain()
        with patch.object(t, "run_owned", side_effect=self.capture):
            return toolchain.prepare(60, self.work, self.work / "target"), toolchain

    def schedule(self, runner_env):
        target = self.work / "target"
        target.mkdir()
        metadata = target / "fixture.rmeta"
        metadata.write_bytes(b"synthetic release metadata")
        lane = d.Lane(self.work, self.environment, target)
        commands = {}
        overlap = Barrier(3, timeout=3)

        def capture(step, argv, ceiling, limit=2 << 20):
            commands[step] = (tuple(map(str, argv)), lane.env["RUSTC"])
            return (Captured(1, 0.01), diagnostic_lines(api_errors())) if step == "api-private" else (Captured(0, 0.01), b"")

        def test_suite(step, artifact, selectors=(), **options):
            if step in d.CONTENTION:
                overlap.wait()
            return "PASS", "TEST_DOUBLE", None, {}

        output = (metadata, d.digest(metadata))

        def artifact_outputs(raw, artifact_dir, release):
            return {"factory_ide": output} if release else dict.fromkeys(d.TESTS, output)

        with (patch.object(lane, "source", return_value={"source": d.CANDIDATE}),
              patch.object(t, "run_owned", side_effect=self.capture), patch.object(lane, "run", side_effect=capture),
              patch.object(d, "cargo_outputs", side_effect=artifact_outputs), patch.object(lane, "tests", side_effect=test_suite),
              redirect_stdout(io.StringIO())):
            aggregate = lane.execute(runner_env)
        return lane.rows, commands, aggregate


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

    def test_api_errors_require_each_intended_symbol_and_reject_unrelated_errors(self):
        records = api_errors()
        self.assertEqual(d.private_api_errors(diagnostic_lines(records)), EXPECTED_PRIVATE_API)
        for invalid in (records[1:], records + [records[0]], records + [
                {"level": "error", "code": {"code": "E0463"}, "message": "missing crate", "spans": []}],
                [records[0] | {"message": "unrelated name"}, *records[1:]], [records[0] | {"spans": []}, *records[1:]]):
            with self.subTest(count=len(invalid)), self.assertRaises(ValueError):
                d.private_api_errors(diagnostic_lines(invalid))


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
        definition = (d.ROOT / ".github/workflows/p14-d19.yml").read_text(encoding="utf-8")
        self.assertIn("branches: [codex/v2-p14-d19-diagnostics]", definition)
        self.assertIn("github.repository_id == '1331414491' && github.event.created && github.run_attempt == 1", definition)
        self.assertEqual(definition.count("runs-on:"), 1)
        self.assertIn("runs-on: windows-2025", definition)
        self.assertIn("timeout-minutes: 35", definition)
        self.assertIn("contents: read", definition)
        self.assertIn("persist-credentials: false", definition)
        self.assertIn("actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803", definition)
        self.assertIn("actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1", definition)
        self.assertIn("run: python -I -B scripts/diagnostics/p14_d19.py", definition)
        self.assertEqual(definition.count("      - uses:"), 2)
        self.assertNotRegex(definition, "artifact|actions/cache|workflow_dispatch|workflow_call|pull_request|self-hosted|write:")
        deadlines = (d.DRIVER_SECONDS, d.BUILD_SECONDS, d.RELEASE_SECONDS, d.API_SECONDS,
                     d.SUITE_SECONDS, d.SERVICES_SECONDS, d.REPLAY_SECONDS, d.CONTROL_SECONDS)
        self.assertEqual(deadlines, (1920, 540, 360, 12, 55, 30, 48, 65))
        self.assertEqual((t.PREPARE_SECONDS, t.INSTALL_SECONDS, t.PROBE_SECONDS), (300, 240, 8))
        ci = (d.ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        release = (d.ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("branches: [main, codex/v2-p14-release-qualification]", ci)
        self.assertNotIn("p14-d19", ci + release)


@unittest.skipUnless(sys.platform == "win32", "Requires native Windows environment and executable")
class WindowsRunner(unittest.TestCase):
    def setUp(self):
        import winreg

        self.registry = {"EditionID": "ServerDatacenter", "CurrentBuildNumber": "26100", "UBR": 33828}
        self.enterContext(patch.object(winreg, "OpenKey", return_value=nullcontext()))
        self.enterContext(patch.object(winreg, "QueryValueEx", side_effect=lambda _, key: (self.registry[key], None)))
        self.runner_env = {"IMAGEOS": "win25-vs2026", "IMAGEVERSION": "20261123.321.1",
                           "RUNNER_VERSION": "2.338.2", "SYSTEMROOT": os.environ["SYSTEMROOT"]}
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="asf-r19-runner-"))).resolve()
        self.lane = d.Lane(self.base, d.child_environment(dict(os.environ)), self.base / "target")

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
        installed = Path(os.environ["USERPROFILE"]) / ".rustup" / "toolchains" / t.PIN / "bin" / "rustc.exe"
        self.assertTrue(installed.is_file(), "Local read-only pinned toolchain fixture is required")
        with installed_toolchain_only():
            actual = self.lane.runner(self.runner_env)
        expected_shell = Path(self.runner_env["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        self.assertEqual(actual["nativeShellSha256"], d.digest(expected_shell))
        self.assertEqual((actual["edition"], actual["build"], actual["image"], actual["revision"], actual["runnerVersion"]),
                         ("ServerDatacenter", "26100.33828", "win25-vs2026", "20261123.321.1", "2.338.2"))
        self.assertEqual((actual["architecture"], actual["label"]), ("AMD64", "windows-2025"))
        self.assertTrue(actual["rustc"].startswith("rustc 1.99.1 "))
        self.assertEqual((actual["toolchain"]["host"], actual["toolchain"]["availability"]), (t.HOST, "PREINSTALLED"))

    def test_runner_version_is_optional_and_validated_when_present(self):
        env = self.runner_env.copy()
        env.pop("RUNNER_VERSION")
        for index, optional in enumerate((env, env | {"RUNNER_VERSION": ""})):
            fixture = ToolchainFixture(self.base / str(index), warm=True)
            lane = d.Lane(fixture.work, fixture.environment, fixture.work / "target")
            with patch.object(t, "run_owned", side_effect=fixture.capture):
                self.assertIsNone(lane.runner(optional)["runnerVersion"])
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
        empty = self.base / "missing-installation"
        empty.mkdir()
        lane = d.Lane(self.base, {"USERPROFILE": str(empty)}, self.base / "target")
        with redirect_stdout(io.StringIO()) as output:
            lane.process("runner", lane.runner, self.runner_env)
        result = json.loads(output.getvalue())
        self.assertEqual(result["classification"], "RUSTUP_UNAVAILABLE")
        self.assertEqual(result["evidence"]["toolchain"]["steps"], [])

    def test_missing_or_empty_native_executable(self):
        with tempfile.TemporaryDirectory() as directory:
            env = self.runner_env | {"SYSTEMROOT": directory}
            self.assert_rejection("NATIVE_SHELL_IDENTITY_REJECTED", env)
            shell = Path(directory) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            shell.parent.mkdir(parents=True)
            shell.touch()
            self.assert_rejection("NATIVE_SHELL_IDENTITY_REJECTED", env)

    def test_scheduler_reaches_both_builds_and_all_receipts(self):
        fixture = ToolchainFixture(self.base / "scheduler")
        self.lane = d.Lane(fixture.work, fixture.environment, fixture.work / "target")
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
              patch.object(t, "run_owned", side_effect=fixture.capture),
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
        observed = self.lane.rows["runner"]["evidence"]["toolchain"]
        self.assertEqual(observed["availability"], "PROVISIONED")
        self.assertEqual([step["stage"] for step in observed["steps"]],
                         ["rustup-version", "provision", "components", "select-rustc", "select-cargo",
                          "rustc-identity", "cargo-identity"])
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
                      patch.object(t, "run_owned") as preparation,
                      patch.object(lane, "build") as builds, patch.object(lane, "tests") as tests,
                      redirect_stdout(io.StringIO())):
                    aggregate = lane.execute(env)
                builds.assert_not_called()
                tests.assert_not_called()
                preparation.assert_not_called()
                self.assertEqual(tuple(lane.rows), d.EXPECTED)
                self.assertEqual(lane.rows[first_failure]["state"], "FAIL")
                self.assertTrue(all(lane.rows[step]["classification"] == "SOURCE_OR_RUNNER_PREREQUISITE"
                                    for step in ("locked-test-build", "release-check")))
                self.assertEqual(aggregate["result"], "FAIL")
                expected = {"FAIL": 1, "BLOCKED": 21} if first_failure == "source" else {"PASS": 1, "FAIL": 1, "BLOCKED": 20}
                self.assertEqual(Counter(row["state"] for row in lane.rows.values()), expected)

    def test_all_receipts_survive_preparation_probe_and_build_failure(self):
        failures = (
            ("provision", t.ProcessObservation(None, 0.1, "TIMEOUT", "TREE_REAPED"), "TOOLCHAIN_PROVISION_TIMEOUT"),
            ("rustc-identity", t.ProcessObservation(19, 0.1, None, "TREE_REAPED"), "TOOLCHAIN_PROBE_NONZERO_EXIT"),
            ("locked-test-build", None, "BUILD_FAILED"),
        )
        for stage, status, classification in failures:
            with self.subTest(stage=stage):
                fixture = ToolchainFixture(self.base / stage)
                lane = d.Lane(fixture.work, fixture.environment, fixture.work / "target")
                if status:
                    fixture.faults[stage] = status

                def compiled(step, argv, ceiling, limit=2 << 20):
                    return Captured(12, 0.01), b""

                with (patch.object(lane, "source", return_value={}),
                      patch.object(t, "run_owned", side_effect=fixture.capture),
                      patch.object(lane, "run", side_effect=compiled) as commands, redirect_stdout(io.StringIO()) as output):
                    result = lane.execute(self.runner_env)
                self.assertEqual(tuple(lane.rows), d.EXPECTED)
                self.assertEqual((len(output.getvalue().splitlines()), result["result"]), (22, "FAIL"))
                self.assertNotIn("private fixture download output", output.getvalue())
                step = stage if stage == "locked-test-build" else "runner"
                self.assertEqual(lane.rows[step]["classification"], classification)
                if status:
                    commands.assert_not_called()
                    entry = lane.rows["runner"]["evidence"]["toolchain"]["steps"][-1]
                    self.assertEqual((entry["stage"], entry["exit"], entry["cleanup"]), (stage, status.exit, "TREE_REAPED"))
                else:
                    self.assertEqual([invocation.args[0] for invocation in commands.call_args_list],
                                     ["locked-test-build", "release-check"])
                    self.assertEqual(lane.rows["release-api-isolation"]["state"], "BLOCKED")

    def test_incomplete_pin_provisions_and_schedules_both_builds(self):
        for incomplete in (False, True):
            with self.subTest(incomplete=incomplete):
                fixture = ToolchainFixture(self.base / str(incomplete), warm=True)
                if incomplete:
                    fixture.remove_existing_clippy()
                before = {path.name: path.read_bytes() for path in fixture.bin.iterdir()}
                rows, commands, aggregate = fixture.schedule(self.runner_env)
                self.assertEqual(tuple(rows), d.EXPECTED)
                self.assertEqual(Counter(row["state"] for row in rows.values()), {"PASS": 21, "BLOCKED": 1})
                self.assertEqual(aggregate["result"], "PASS")
                evidence = rows["runner"]["evidence"]["toolchain"]
                expected = "PRESENT_INCOMPLETE" if incomplete else "PRESENT_COMPLETE"
                self.assertEqual(evidence["initialInstallationState"], expected)
                self.assertEqual(evidence["availability"], "PROVISIONED" if incomplete else "PREINSTALLED")
                selected = fixture.replacement_bin if incomplete else fixture.bin
                self.assertEqual([step["stage"] for step in evidence["steps"]].count("provision"), int(incomplete))
                for step in ("locked-test-build", "release-check"):
                    self.assertEqual((commands[step][0][0], commands[step][1]),
                                     (str(selected / "cargo.exe"), str(selected / "rustc.exe")))
                for step in ("api-public", "api-private"):
                    self.assertEqual(commands[step][0][0], str(selected / "rustc.exe"))
                self.assertEqual(evidence["executablesSha256"]["rustc"], t.binary_identity(selected / "rustc.exe"))
                self.assertEqual({path.name: path.read_bytes() for path in fixture.bin.iterdir()}, before)

    def test_incomplete_replacement_failures_block_both_builds_without_retry(self):
        cases = (
            ("timeout", t.ProcessObservation(None, 0.1, "TIMEOUT", "TREE_REAPED"), "TOOLCHAIN_PROVISION_TIMEOUT"),
            ("exit", t.ProcessObservation(19, 0.1, None, "TREE_REAPED"), "TOOLCHAIN_PROVISION_NONZERO_EXIT"),
            ("still-incomplete", None, "TOOLCHAIN_COMPONENT_MISSING"),
        )
        for name, status, expected in cases:
            with self.subTest(name=name):
                fixture = ToolchainFixture(self.base / name, warm=True)
                fixture.remove_existing_clippy()
                if status:
                    fixture.faults["provision"] = status
                else:
                    fixture.components = tuple(name for name in t.COMPONENTS if name != "rustfmt")
                rows, commands, aggregate = fixture.schedule(self.runner_env)
                row = rows["runner"]
                evidence = row["evidence"]["toolchain"]
                self.assertEqual(row["classification"], expected)
                self.assertEqual(evidence["initialInstallationState"], "PRESENT_INCOMPLETE")
                install = [step for step in evidence["steps"] if step["stage"] == "provision"]
                self.assertEqual(len(install), 1)
                self.assertEqual(install[0]["exit"], status.exit if status else 0)
                self.assertEqual(install[0]["cleanup"], "TREE_REAPED")
                self.assertEqual(tuple(rows), d.EXPECTED)
                self.assertEqual(aggregate["result"], "FAIL")
                self.assertEqual(commands, {})
                self.assertTrue(all(rows[step]["classification"] == "SOURCE_OR_RUNNER_PREREQUISITE"
                                    for step in ("locked-test-build", "release-check")))


@unittest.skipUnless(sys.platform == "win32", "Requires native Windows fixture paths")
class ToolchainContracts(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="asf-r19-toolchain-"))).resolve()

    def fixture(self, name, *, warm=False):
        return ToolchainFixture(self.base / name, warm=warm)

    def test_cold_install_is_explicit_official_and_confined(self):
        fixture = self.fixture("cold")
        observed, prepared = fixture.prepare()
        action, environment, timeout = fixture.calls[1]
        self.assertEqual(action, (str(fixture.rustup), "toolchain", "install", t.PIN, "--profile", "minimal",
                                  "--component", "clippy", "--component", "rustfmt", "--no-self-update"))
        self.assertEqual(environment["RUSTUP_DIST_SERVER"], t.DIST_SERVER)
        self.assertEqual(environment["RUSTUP_AUTO_INSTALL"], "0")
        self.assertEqual(Path(environment["RUSTUP_HOME"]), fixture.work / "rustup")
        self.assertEqual(Path(environment["CARGO_HOME"]), fixture.work / "cargo")
        self.assertLessEqual(timeout, t.INSTALL_SECONDS)
        self.assertEqual(observed["availability"], "PROVISIONED")
        self.assertEqual(observed["initialInstallationState"], "ABSENT")
        self.assertEqual(prepared.env["RUSTUP_TOOLCHAIN"], t.PIN)
        self.assertEqual(observed["components"], list(t.COMPONENTS))
        self.assertTrue(all(step["cleanup"] == "TREE_REAPED" for step in observed["steps"]))

    def test_wrong_default_and_incompatible_overrides_cannot_select_another_compiler(self):
        fixture = self.fixture("override", warm=True)
        other = fixture.profile / ".rustup" / "toolchains" / "stable-x86_64-pc-windows-msvc" / "bin" / "rustc.exe"
        native_fixture(other, "different-default")
        settings = fixture.profile / ".rustup" / "settings.toml"
        settings.write_bytes(b'default_toolchain = "stable-x86_64-pc-windows-msvc"\n')
        before = settings.read_bytes()
        opposed = {"rustup_toolchain": "stable", "rUsTc": str(other), "RUSTC_WRAPPER": "unapproved-wrapper",
                   "RUSTC_WORKSPACE_WRAPPER": "unapproved-wrapper", "CARGO_BUILD_RUSTC": str(other),
                   "CARGO_BUILD_RUSTC_WRAPPER": "unapproved-wrapper", "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER": "unapproved-wrapper",
                   "CARGO_BUILD_TARGET": "aarch64-pc-windows-msvc", "CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER": "wrong-linker",
                   "CARGO_ENCODED_RUSTFLAGS": "malformed", "RUST_TEST_THREADS": "1", "CARGO_HOME": str(other.parent),
                   "RUSTUP_HOME": str(other.parent), "RUSTUP_DIST_SERVER": "unapproved-distribution",
                   "RUSTUP_UPDATE_ROOT": "unapproved-update-root", "https_proxy": "unapproved-proxy",
                   "gh_token": "fake"}
        fixture.environment.update(opposed, PATH=str(other.parent))
        observed, prepared = fixture.prepare()
        self.assertEqual(observed["availability"], "PREINSTALLED")
        self.assertEqual(observed["initialInstallationState"], "PRESENT_COMPLETE")
        self.assertNotIn("provision", [step["stage"] for step in observed["steps"]])
        self.assertEqual(settings.read_bytes(), before)
        self.assertEqual(fixture.environment["RUSTC_WRAPPER"], "unapproved-wrapper")
        self.assertEqual((prepared.env["RUSTC_WRAPPER"], prepared.env["RUSTC_WORKSPACE_WRAPPER"]), ("", ""))
        self.assertEqual(prepared.env["RUSTC"], str(fixture.bin / "rustc.exe"))
        self.assertEqual(prepared.env["RUSTUP_TOOLCHAIN"], t.PIN)
        for _, selected, _ in fixture.calls:
            self.assertFalse(any(value in selected.values() for value in ("unapproved-wrapper", "unapproved-proxy",
                                   "unapproved-distribution", "unapproved-update-root", "fake")))
            self.assertNotIn("CARGO_BUILD_TARGET", selected)
        self.assertEqual(fixture.calls[-2][0], (str(fixture.bin / "rustc.exe"), "-vV"))
        self.assertEqual(fixture.calls[-1][0], (str(fixture.bin / "cargo.exe"), "--version"))

    def test_phase_failure_taxonomy_and_reaping_evidence(self):
        cases = ((None, "TIMEOUT", "TREE_REAPED"), (None, "LAUNCH_FAILURE", "NO_PROCESS"), (33, None, "TREE_REAPED"))
        for step, prefix in (("provision", "TOOLCHAIN_PROVISION"), ("rustc-identity", "TOOLCHAIN_PROBE")):
            for index, (exit_code, problem, cleanup) in enumerate(cases):
                with self.subTest(step=step, problem=problem):
                    fixture = self.fixture(f"{step}-{index}")
                    fixture.faults[step] = t.ProcessObservation(exit_code, 0.02, problem, cleanup)
                    with self.assertRaises(t.ToolchainFailure) as failure:
                        fixture.prepare()
                    self.assertEqual(failure.exception.classification, prefix + "_" + (problem or "NONZERO_EXIT"))
                    self.assertEqual(failure.exception.evidence["steps"][-1]["exit"], exit_code)
                    self.assertEqual(failure.exception.evidence["steps"][-1]["cleanup"], cleanup)

    def test_missing_component_or_compiler_member_provisions_once(self):
        for member in ("clippy", "rustfmt", "rust-std", "cargo.exe", "rustc.exe"):
            with self.subTest(member=member):
                fixture = self.fixture(member, warm=True)
                if member.endswith(".exe"):
                    (fixture.bin / member).unlink()
                else:
                    fixture.existing_components = tuple(name for name in t.COMPONENTS if name != member)
                before = {path.name: path.read_bytes() for path in fixture.bin.iterdir()}
                observed, selected = fixture.prepare()
                self.assertEqual(observed["initialInstallationState"], "PRESENT_INCOMPLETE")
                self.assertEqual(observed["availability"], "PROVISIONED")
                install = [(args, env, timeout) for args, env, timeout in fixture.calls if args[1:3] == ("toolchain", "install")]
                self.assertEqual(len(install), 1)
                args, env, timeout = install[0]
                self.assertEqual(args[3:], (t.PIN, "--profile", "minimal", "--component", "clippy",
                                            "--component", "rustfmt", "--no-self-update"))
                self.assertEqual(Path(env["RUSTUP_HOME"]), fixture.disposable_home)
                self.assertEqual(env["RUSTUP_DIST_SERVER"], t.DIST_SERVER)
                self.assertLessEqual(timeout, t.INSTALL_SECONDS)
                self.assertEqual(selected.command("rustc"), fixture.replacement_bin / "rustc.exe")
                self.assertEqual(selected.command("cargo"), fixture.replacement_bin / "cargo.exe")
                self.assertEqual({path.name: path.read_bytes() for path in fixture.bin.iterdir()}, before)

    def test_invalid_member_or_ancestor_is_not_recoverable(self):
        invalid_member = self.fixture("invalid-member", warm=True)
        invalid_member.remove_existing_clippy()
        (invalid_member.bin / "rustc.exe").write_bytes(b"not a native executable")
        invalid_ancestor = self.fixture("invalid-ancestor")
        invalid_ancestor.existing_home.write_bytes(b"not a directory")
        for fixture in (invalid_member, invalid_ancestor):
            with self.subTest(fixture=fixture.base.name), self.assertRaises(t.ToolchainFailure) as failure:
                fixture.prepare()
            self.assertEqual(failure.exception.classification, "TOOLCHAIN_SELECTION_MISMATCH")
            self.assertEqual(failure.exception.evidence["initialInstallationState"], "PRESENT_INVALID")
            self.assertEqual([step["stage"] for step in failure.exception.evidence["steps"]], ["rustup-version"])
            self.assertFalse(fixture.replacement_bin.exists())

    def test_wrong_existing_identity_remains_invalid(self):
        cases = (
            ("compiler", compiler_output("1.100.1"), "TOOLCHAIN_VERSION_MISMATCH"),
            ("compiler", compiler_output(host="x86_64-pc-windows-gnu"), "TOOLCHAIN_HOST_MISMATCH"),
            ("cargo", b"cargo 1.100.1 (5f94df478 2026-08-27)\n", "CARGO_IDENTITY_REJECTED"),
        )
        for name, output, category in cases:
            with self.subTest(category=category):
                fixture = self.fixture(category, warm=True)
                setattr(fixture, name, output)
                with self.assertRaises(t.ToolchainFailure) as failure:
                    fixture.prepare()
                self.assertEqual(failure.exception.classification, category)
                self.assertEqual(failure.exception.evidence["initialInstallationState"], "PRESENT_INVALID")
                self.assertTrue(all(step["stage"] != "provision" for step in failure.exception.evidence["steps"]))

    def test_preparation_fails_closed_on_missing_components_output_and_cleanup(self):
        variants = (
            ("missing-install", {"install_files": False}, "TOOLCHAIN_NOT_INSTALLED"),
            ("missing-component", {"components": ("cargo", "rustc", "rust-std", "rustfmt")}, "TOOLCHAIN_COMPONENT_MISSING"),
            ("bad-version", {"compiler": compiler_output("1.100.1")}, "TOOLCHAIN_VERSION_MISMATCH"),
            ("non-native", {"compiler": compiler_output(host="x86_64-pc-windows-gnu")}, "TOOLCHAIN_HOST_MISMATCH"),
            ("wrong-arch", {"compiler": compiler_output(host="aarch64-pc-windows-msvc")}, "TOOLCHAIN_HOST_MISMATCH"),
            ("malformed", {"compiler": b"\xffprivate-encoding"}, "TOOLCHAIN_OUTPUT_INVALID"),
            ("missing-release", {"compiler": compiler_output().replace(b"release: 1.99.1\n", b"")}, "TOOLCHAIN_OUTPUT_INVALID"),
            ("bad-cargo", {"cargo": b"cargo 1.100.1 (5f94df478 2026-08-27)\n"}, "CARGO_IDENTITY_REJECTED"),
            ("cleanup", {"faults": {"provision": t.ProcessObservation(None, 0.1, "CLEANUP_FAILURE", "UNVERIFIED")}},
             "TOOLCHAIN_CLEANUP_FAILURE"),
        )
        for name, changes, classification in variants:
            with self.subTest(name=name):
                fixture = self.fixture(name)
                for key, value in changes.items():
                    setattr(fixture, key, value)
                with self.assertRaises(t.ToolchainFailure) as failure:
                    fixture.prepare()
                self.assertEqual(failure.exception.classification, classification)

    def test_selection_rejects_wrong_path_and_changed_executable(self):
        fixture = self.fixture("redirect")
        redirected = fixture.base / "other" / "rustc.exe"
        native_fixture(redirected, "different")
        fixture.rustc_selection = redirected
        with self.assertRaises(t.ToolchainFailure) as rejected:
            fixture.prepare()
        self.assertEqual(rejected.exception.classification, "TOOLCHAIN_SELECTION_MISMATCH")
        fixture = self.fixture("changed", warm=True)
        _, prepared = fixture.prepare()
        native_fixture(fixture.bin / "rustc.exe", "modified-after-verification")
        with self.assertRaises(t.ToolchainFailure) as rejected:
            prepared.build_command("cargo")
        self.assertEqual(rejected.exception.classification, "TOOLCHAIN_SELECTION_MISMATCH")

    def test_cfg_search_rejects_ambient_compiler_selection(self):
        fixture = self.fixture("ambient")
        config = fixture.base / ".cargo" / "config.toml"
        config.parent.mkdir()
        config.write_bytes(b'[build]\nrustc = "unapproved-binary"\n')
        with self.assertRaises(t.ToolchainFailure) as rejected:
            fixture.prepare()
        self.assertEqual(rejected.exception.classification, "TOOLCHAIN_SELECTION_MISMATCH")

    def test_build_and_downstream_commands_use_exact_paths_and_existing_flags(self):
        fixture = self.fixture("build")
        _, prepared = fixture.prepare()
        target = fixture.work / "target"
        target.mkdir()
        metadata = target / "fixture.rmeta"
        metadata.write_bytes(b"fixture")
        output = (metadata, d.digest(metadata))
        lane = d.Lane(fixture.work, prepared.env, target)
        lane.toolchain = prepared
        calls = {}

        def capture(step, argv, ceiling, limit=2 << 20):
            calls[step] = tuple(map(str, argv)), ceiling, lane.env.copy()
            return (Captured(1, 0.01), diagnostic_lines(api_errors())) if step == "api-private" else (Captured(0, 0.01), b"")

        with (patch.object(lane, "run", side_effect=capture), patch.object(d, "cargo_outputs", return_value={"factory_ide": output}),
              redirect_stdout(io.StringIO())):
            lane.build(False)
            release = lane.build(True)
            verdict = lane.release_api(release["factory_ide"])
        for stage in ("locked-test-build", "release-check"):
            self.assertEqual(calls[stage][0][0], str(fixture.bin / "cargo.exe"))
            self.assertIn("--locked", calls[stage][0])
            self.assertEqual(calls[stage][2]["RUSTC"], str(fixture.bin / "rustc.exe"))
        self.assertIn("--no-run", calls["locked-test-build"][0])
        self.assertIn("--release", calls["release-check"][0])
        for stage in ("api-public", "api-private"):
            self.assertEqual(calls[stage][0][0], str(fixture.bin / "rustc.exe"))
            self.assertIn(f"factory_ide={metadata}", calls[stage][0])
            self.assertEqual(calls[stage][1], d.API_SECONDS)
        self.assertEqual(verdict["surface"]["private"]["expectedErrors"], EXPECTED_PRIVATE_API)


@unittest.skipUnless(sys.platform == "win32", "Requires real Windows process containment")
class WindowsProcess(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="asf-r19-process-"))).resolve()

    def run_fixture(self, script, *, timeout=4, limit=t.OUTPUT_LIMIT):
        return t.run_owned([sys.executable, "-I", "-B", "-c", script], cwd=self.work, environment=dict(os.environ),
                           timeout=timeout, limit=limit)

    def test_real_exit_launch_and_output_bounds(self):
        success, data = self.run_fixture("print('owned-process-fixture')")
        self.assertEqual((success.exit, success.problem, success.cleanup), (0, None, "TREE_REAPED"))
        self.assertEqual(data.strip(), b"owned-process-fixture")
        failed, _ = self.run_fixture("import sys; sys.exit(37)")
        self.assertEqual((failed.exit, failed.problem, failed.cleanup), (37, None, "TREE_REAPED"))
        missing, _ = t.run_owned([self.work / "missing.exe"], cwd=self.work, environment=dict(os.environ), timeout=1)
        self.assertEqual((missing.exit, missing.problem, missing.cleanup), (None, "LAUNCH_FAILURE", "NO_PROCESS"))
        overflow, raw = self.run_fixture("import sys; sys.stdout.buffer.write(b'x' * 4096); sys.stdout.flush()", limit=128)
        self.assertEqual((overflow.exit, overflow.problem, overflow.cleanup), (None, "OUTPUT_LIMIT", "TREE_REAPED"))
        self.assertLessEqual(len(raw), 128)

    def test_timeout_reaps_owned_parent_and_descendant(self):
        import ctypes
        from ctypes import wintypes
        import _winapi as winapi

        pid_file = self.work / "pids.txt"
        script = ("import os, subprocess, sys, time\n"
                  "from pathlib import Path\n"
                  "child = subprocess.Popen([sys.executable, '-I', '-B', '-c', 'import time; time.sleep(20)'])\n"
                  f"Path({str(pid_file)!r}).write_text(f'{{os.getpid()}} {{child.pid}}', encoding='ascii')\n"
                  "time.sleep(20)\n")
        timed_out, _ = self.run_fixture(script, timeout=1.5)
        self.assertEqual((timed_out.exit, timed_out.problem, timed_out.cleanup), (None, "TIMEOUT", "TREE_REAPED"))
        pids = [int(pid) for pid in pid_file.read_text(encoding="ascii").split()]
        self.assertEqual(len(set(pids)), 2)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        for pid in pids:
            handle = kernel.OpenProcess(0x00100000, False, pid)
            if handle:
                try:
                    self.assertEqual(winapi.WaitForSingleObject(handle, 0), winapi.WAIT_OBJECT_0)
                finally:
                    winapi.CloseHandle(handle)
            else:
                self.assertEqual(ctypes.get_last_error(), 87)

    def test_failed_assignment_reaps_suspended_child_before_execution(self):
        marker = self.work / "unexpected.txt"
        new_job = t.WindowsJob()
        with (patch.object(t, "WindowsJob", return_value=new_job),
              patch.object(new_job.kernel, "AssignProcessToJobObject", return_value=False)):
            unavailable, _ = self.run_fixture(f"from pathlib import Path; Path({str(marker)!r}).touch()")
        self.assertEqual((unavailable.exit, unavailable.problem, unavailable.cleanup),
                         (None, "LAUNCH_FAILURE", "SUSPENDED_PROCESS_REAPED"))
        self.assertFalse(marker.exists())

    def test_real_cargo_child_compiler_and_downstream_private_error_reasons(self):
        source = self.work / "crate"
        origin = source / d.TESTS["factory_ide"]
        origin.parent.mkdir(parents=True)
        origin.write_text(
            "pub struct IdeManager;\n"
            "impl IdeManager { pub fn start_terminal() {} fn start_terminal_inner() {} }\n"
            "enum TerminalLaunch { Standard }\n"
            "#[cfg(test)] mod native_acceptance {}\n",
            encoding="ascii",
        )
        (source / "Cargo.toml").write_text(
            '[package]\nname = "factory-ide"\nversion = "0.0.0"\nedition = "2021"\n'
            f'[lib]\npath = "{d.TESTS["factory_ide"]}"\n',
            encoding="ascii",
        )
        (source / "Cargo.lock").write_text('version = 4\n[[package]]\nname = "factory-ide"\nversion = "0.0.0"\n', encoding="ascii")
        installed = Path(os.environ["USERPROFILE"]) / ".rustup" / "toolchains" / t.PIN / "bin" / "rustc.exe"
        self.assertTrue(installed.is_file(), "Local read-only pinned toolchain fixture is required")
        target = self.work / "target"
        environment = dict(os.environ) | {"RUSTC": "unapproved-synthetic-rustc", "RUSTUP_TOOLCHAIN": "stable",
                                         "RUSTC_WRAPPER": "unapproved-synthetic-wrapper"}
        lane = d.Lane(self.work, environment, target)
        lane.toolchain = t.Toolchain(self.work, environment)
        with installed_toolchain_only():
            prepared = lane.toolchain.prepare(25, source, target)
        self.assertEqual(prepared["availability"], "PREINSTALLED")
        lane.env = lane.toolchain.env
        command = [lane.toolchain.build_command("cargo"), "check", "--release", "--locked", "--offline",
                   "--message-format", "json", "-j", "1", "-p", "factory-ide", "--lib", "-vv"]
        status, raw = t.run_owned(command, cwd=source, environment=lane.env, timeout=12, limit=1 << 20)
        self.assertEqual((status.exit, status.problem, status.cleanup), (0, None, "TREE_REAPED"))
        running = [line for line in raw.decode("utf-8").splitlines() if line.lstrip().startswith("Running ")]
        expected = str(installed).casefold()
        self.assertTrue(any(expected in line.casefold() and " --crate-name factory_ide " in line for line in running))
        with patch.object(d, "ROOT", source):
            artifacts = d.cargo_outputs(raw, target, True)
            actual = lane.release_api(artifacts["factory_ide"])
        self.assertEqual(actual["surface"]["public"]["exit"], 0)
        self.assertEqual(actual["surface"]["private"]["expectedErrors"], EXPECTED_PRIVATE_API)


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
