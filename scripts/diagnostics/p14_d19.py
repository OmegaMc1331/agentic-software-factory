"""Focused release-fixture validation on the single authorized Windows runner."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts/v2_p14"), str(Path(__file__).resolve().parent)]
from ci_capture import capture, child_environment
from ci_privacy import is_link
from p14_d19_toolchain import Toolchain, ToolchainFailure

R11 = "5ce8420e90860d1a781efd51769d0e12394865ed"
CANDIDATE = "c2ed25d3e684f1cc94f8d557956cac3afeb00f9a"
REF = "refs/heads/codex/v2-p14-d19-diagnostics"
REPO = "OmegaMc1331/agentic-software-factory"
REPOSITORY_ID = 1331414491
DRIVER_SECONDS = 32 * 60
BUILD_SECONDS = 9 * 60
RELEASE_SECONDS = 6 * 60
SUITE_SECONDS = 55
SERVICES_SECONDS = 30
REPLAY_SECONDS = 48
CONTROL_SECONDS = 65
API_SECONDS = 12
NATIVE = "native_acceptance::native_powershell_starts_with_filtered_os_environment"
HISTORICAL = "historical-ordinary"
TESTS = {
    "factory_ide": "crates/factory-ide/src/lib.rs",
    "services": "crates/factory-ide/tests/services.rs",
    "terminal_stream": "crates/factory-ide/tests/terminal_stream.rs",
    "factory_runtime": "crates/factory-runtime/src/lib.rs",
    "factory_proc": "crates/factory-proc/src/lib.rs",
}
RUNTIME_TESTS = (
    "tests::interactive_session_has_a_real_terminal_and_persists_its_mode",
    "tests::slow_terminal_subscriber_does_not_stop_the_pty_or_healthy_stream",
    "tests::terminal_snapshot_and_live_output_do_not_overlap",
    "tests::terminal_close_drains_queued_output_before_disconnecting",
)
CONTENTION = tuple(f"contended-{index}" for index in range(1, 4))
FRESH = tuple(f"fresh-{index}" for index in range(1, 7))
EXPECTED = (
    "source", "runner", "locked-test-build", "release-check", "release-api-isolation",
    "ide-library-serial", "ide-services-serial", "ide-library-normal", "ide-services-normal",
    *FRESH, *CONTENTION, "cursor-stream", "runtime-terminal", "process-supervision", HISTORICAL,
)
LOCKS = (
    "Cargo.toml", "Cargo.lock", "rust-toolchain.toml", "apps/dashboard/package-lock.json",
    ".github/workflows/ci.yml", ".github/workflows/release.yml",
    "scripts/v2_p14/gates.py", "crates/factory-ide/src/config.rs",
    "crates/factory-runtime/src/development.rs",
)
FAILURES = (
    "PARENT_SENTINEL_MISSING", "PARENT_CONTAMINATION_MISSING", "FILTER_POLICY",
    "TRUST_PROCESS", "TRUST_POLICY", "TRUST_RESPONSE", "FILTERED_FIXTURE",
    "NATIVE_START", "PROCESS_IMAGE", "CHILD_BOUNDARY", "STARTUP_TIMEOUT",
    "INPUT_WRITE", "COMPLETION_TIMEOUT", "COMMAND_REJECTED", "CREDENTIAL_LEAK",
    "PROOF_BYTES", "MODULE_BINDING", "NATIVE_CLEANUP", "FIXTURE_CLEANUP",
    "UNAPPROVED_EXECUTABLE", "UNCONFIRMED_START", "UNAUTHORIZED_ROOT",
    "INVALID_CACHE_ACCEPTED", "INVALID_MODULE_ACCEPTED", "ENVIRONMENT_SURFACE",
    "STREAM_CLOSED", "RUNTIME_IDENTITY", "WORKER_FAILED",
)
TRUE_FIELDS = (
    "parent_sentinel", "filtered_credential", "positive_detection", "original_cmdlets_executed",
    "exact_proof_bytes", "fixture_removed",
)
OBS_TRUE_FIELDS = ("image_matches", "effective_boundary", "stopped_and_reaped")
SHA = re.compile(r"[a-f0-9]{64}\Z")
VERSION = re.compile(r"5\.1\.[0-9]{1,6}\.[0-9]{1,6}\Z")
RESULT = re.compile(rb"(?m)^test result: ok\. ([0-9]{1,5}) passed; 0 failed; ([0-9]{1,5}) ignored;")


def require(check):
    if not check:
        raise ValueError("Invalid R17 evidence")


class RunnerPrerequisiteError(ValueError):
    def __init__(self, classification):
        super().__init__("Runner prerequisite rejected")
        self.classification = classification


def require_runner(check, classification):
    if not check:
        raise RunnerPrerequisiteError(classification)


def unique(pairs):
    row = {}
    for key, value in pairs:
        require(key not in row)
        row[key] = value
    return row


def digest(path, limit=256 << 20):
    path_info = path.lstat()
    require(not is_link(path_info) and path.is_file() and 0 < path_info.st_size <= limit)
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def native_receipt(raw):
    prefix = b"ASF_R17_NATIVE:"
    lines = [line[len(prefix):] for line in raw.splitlines() if line.startswith(prefix)]
    require(len(lines) == 1 and len(lines[0]) < 4096)
    row = json.loads(lines[0].decode("ascii"), object_pairs_hook=unique)
    require(type(row) is dict and set(row) == {
        *TRUE_FIELDS, "native_sha256", "engine_sha256", "command_assemblies_sha256",
        "verified_module_members", "filtered", "positive",
    })
    require(all(row[key] is True for key in TRUE_FIELDS) and row["verified_module_members"] == 5)
    require(all(type(row[key]) is list and len(row[key]) == 2 for key in ("engine_sha256", "command_assemblies_sha256")))
    require(all(type(value) is str and SHA.fullmatch(value) for value in [
        row["native_sha256"], *row["engine_sha256"], *row["command_assemblies_sha256"],
    ]))
    for observation in (row["filtered"], row["positive"]):
        require(type(observation) is dict and set(observation) == {
            *OBS_TRUE_FIELDS, "runtime", "startup_ms", "command_ms", "queries", "responses", "binding",
        })
        require(all(observation[key] is True for key in OBS_TRUE_FIELDS) and VERSION.fullmatch(observation["runtime"]))
        for key, maximum in (("startup_ms", 9000), ("command_ms", 7000), ("queries", 4096), ("responses", 4096)):
            require(type(observation[key]) is int and 0 <= observation[key] <= maximum)
        require(type(observation["binding"]) is int and observation["binding"] in (1, 2))
        require(observation["queries"] == observation["responses"])
    require(row["filtered"]["runtime"] == row["positive"]["runtime"])
    return row


def private_api_errors(raw):
    wanted = {
        (1, "E0432"): ("fixtureModule", "native_acceptance"),
        (1, "E0433"): ("fixtureModule", "native_acceptance"),
        (2, "E0432"): ("hermeticVariant", "HermeticPowerShell"),
        (2, "E0603"): ("launchEnum", "TerminalLaunch"),
        (3, "E0624"): ("launchHelper", "start_terminal_inner"),
    }
    found = {}
    for line in raw.splitlines():
        record = json.loads(line.decode("utf-8"), object_pairs_hook=unique)
        require(type(record) is dict)
        if record.get("level") != "error":
            continue
        code = record.get("code")
        if code is None and record.get("message") == "aborting due to 4 previous errors":
            continue
        require(type(code) is dict and type(record.get("spans")) is list
                and all(type(span) is dict for span in record["spans"]))
        primary = [span for span in record["spans"] if span.get("is_primary") is True]
        require(len(primary) == 1 and type(primary[0].get("line_start")) is int and type(code.get("code")) is str)
        key = (primary[0]["line_start"], code["code"])
        require(key in wanted)
        identity, symbol = wanted[key]
        require(identity not in found and type(record.get("message")) is str and symbol in record["message"])
        found[identity] = code["code"]
    require(len(found) == 4)
    return found


def event_eligible(event, env):
    return (env.get("GITHUB_ACTIONS") == "true" and env.get("GITHUB_EVENT_NAME") == "push"
            and env.get("GITHUB_RUN_ATTEMPT") == "1" and env.get("GITHUB_REF") == REF
            and env.get("GITHUB_REPOSITORY") == REPO and event.get("ref") == REF
            and event.get("created") is True and event.get("deleted") is False
            and event.get("forced") is False and event.get("before") == "0" * 40
            and event.get("after") == env.get("GITHUB_SHA")
            and event.get("repository", {}).get("id") == REPOSITORY_ID)


class Lane:
    def __init__(self, work, env, target):
        self.work = work
        self.env = env
        self.target = target
        self.head = None
        self.started = time.monotonic()
        self.rows = {}
        self.toolchain = None

    def run(self, step, argv, ceiling, limit=2 << 20):
        remaining = DRIVER_SECONDS - (time.monotonic() - self.started)
        require(remaining > 5)
        log = self.work / (step + ".private")
        status = capture(list(map(str, argv)), log, cwd=ROOT, environment=self.env,
                         timeout=min(ceiling, remaining - 5), limit=limit)
        return status, log.read_bytes() if log.is_file() else b""

    def git(self, *args):
        return subprocess.run(["git", "--no-replace-objects", *args], cwd=ROOT, env=self.env,
                              capture_output=True, timeout=5, check=True).stdout

    def source(self, env):
        event_path = Path(env["GITHUB_EVENT_PATH"])
        require(event_path.stat().st_size <= 2 << 20)
        event = json.loads(event_path.read_bytes())
        require(event_eligible(event, env))
        self.head = self.git("rev-parse", "HEAD").decode("ascii").strip()
        require(re.fullmatch(r"[a-f0-9]{40}", self.head) and self.head == env["GITHUB_SHA"])
        require(self.git("rev-parse", "HEAD^", "HEAD^^").decode("ascii").splitlines() == [CANDIDATE, R11])
        require(self.git("status", "--porcelain", "--untracked-files=all") == b"")
        checks = {}
        for name in LOCKS:
            original = self.git("show", f"{R11}:{name}")
            require(original == self.git("show", f"HEAD:{name}"))
            checks[name] = sha256(original).hexdigest()
        return {"source": CANDIDATE, "diagnostic": self.head, "lockedInputs": checks}

    def runner(self, env):
        require_runner(sys.platform == "win32" and platform.machine().upper() == "AMD64", "RUNNER_PLATFORM_REJECTED")
        from winreg import HKEY_LOCAL_MACHINE, OpenKey, QueryValueEx

        try:
            with OpenKey(HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as key:
                edition = QueryValueEx(key, "EditionID")[0]
                build = QueryValueEx(key, "CurrentBuildNumber")[0]
                revision = QueryValueEx(key, "UBR")[0]
        except OSError:
            raise RunnerPrerequisiteError("RUNNER_REGISTRY_REJECTED") from None
        require_runner(type(edition) is str and re.fullmatch(r"Server(Datacenter|Standard)(Eval)?", edition),
                       "RUNNER_EDITION_REJECTED")
        require_runner(type(build) is str and re.fullmatch(r"[0-9]{4,6}", build) and
                       type(revision) is int and 0 <= revision <= 999999, "RUNNER_BUILD_REJECTED")

        # A Windows os.environ snapshot contains the mapping's uppercase keys.
        image, version, agent = (env.get(key, "") for key in ("IMAGEOS", "IMAGEVERSION", "RUNNER_VERSION"))
        require_runner(bool(image), "RUNNER_IMAGE_MISSING")
        require_runner(type(image) is str and re.fullmatch(r"(win25|win2025|windows-2025)(-vs20[0-9]{2})?", image),
                       "RUNNER_IMAGE_INVALID")
        require_runner(bool(version), "RUNNER_REVISION_MISSING")
        require_runner(type(version) is str and re.fullmatch(r"[0-9]{8}\.[0-9]{1,6}\.[0-9]{1,6}", version),
                       "RUNNER_REVISION_INVALID")
        require_runner(not agent or (type(agent) is str and re.fullmatch(r"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}", agent)),
                       "RUNNER_VERSION_INVALID")
        root = env.get("SYSTEMROOT")
        require_runner(bool(root), "SYSTEM_ROOT_MISSING")
        try:
            shell = Path(root) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            shell_digest = digest(shell, 16 << 20)
        except (OSError, ValueError, TypeError):
            raise RunnerPrerequisiteError("NATIVE_SHELL_IDENTITY_REJECTED") from None
        self.toolchain = Toolchain(self.work, self.env)
        toolchain = self.toolchain.prepare(DRIVER_SECONDS - (time.monotonic() - self.started) - 5, ROOT, self.target)
        self.env = self.toolchain.env
        return {"edition": edition, "build": f"{build}.{revision}", "architecture": "AMD64",
                "label": "windows-2025", "image": image, "revision": version, "runnerVersion": agent or None,
                "rustc": toolchain["rustc"], "nativeShellSha256": shell_digest, "toolchain": toolchain}

    def row(self, step, state, category, status=None, evidence=None):
        require(step in EXPECTED and step not in self.rows)
        row = {"kind": "receipt", "step": step, "state": state, "classification": category,
               "exit": status.exit if status else None, "seconds": status.seconds if status else None,
               "evidence": evidence}
        self.rows[step] = row
        print(json.dumps(row, ensure_ascii=True, allow_nan=False, separators=(",", ":")), flush=True)

    def process(self, step, getattr_evidence, *args):
        try:
            self.row(step, "PASS", "VERIFIED", evidence=getattr_evidence(*args))
        except RunnerPrerequisiteError as error:
            self.row(step, "FAIL", error.classification)
        except ToolchainFailure as error:
            evidence = {"toolchain": error.evidence} if error.evidence is not None else None
            self.row(step, "FAIL", error.classification, evidence=evidence)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            self.row(step, "FAIL", "PREREQUISITE_REJECTED")

    def build(self, release):
        step = "release-check" if release else "locked-test-build"
        try:
            executable = self.toolchain.build_command("cargo")
        except ToolchainFailure as error:
            self.row(step, "FAIL", error.classification)
            return {}
        cargo = [executable, "check" if release else "test", "--locked", "-j", "1",
                 "--message-format", "json", "-p", "factory-ide", "--lib"]
        if release:
            cargo += ["--release"]
        else:
            cargo += ["--no-run", "-p", "factory-runtime", "-p", "factory-proc", "--test", "services", "--test", "terminal_stream"]
        status, raw = self.run(step, cargo, RELEASE_SECONDS if release else BUILD_SECONDS, 12 << 20)
        if status.exit != 0 or status.problem:
            self.row(step, "FAIL", "BUILD_FAILED", status)
            return {}
        try:
            outputs = cargo_outputs(raw, self.target, release)
            self.row(step, "PASS", "EXECUTABLES_VERIFIED" if not release else "NON_TEST_RELEASE_CHECK",
                     status, {name: checksum for name, (_, checksum) in outputs.items()})
            return outputs
        except (OSError, ValueError, TypeError, KeyError):
            self.row(step, "FAIL", "BUILD_EVIDENCE_REJECTED", status)
            return {}

    def release_api(self, output):
        metadata, expected = output
        require(digest(metadata) == expected)
        checks = {
            "public": "pub fn probe(){let _ = factory_ide::IdeManager::start_terminal;}\n",
            "private": (
                "use factory_ide::native_acceptance;\nuse factory_ide::TerminalLaunch::HermeticPowerShell;\n"
                "pub fn probe(){let _ = factory_ide::IdeManager::start_terminal_inner;}\n"
            ),
        }
        receipts = {}
        for name, source in checks.items():
            path = self.work / (name + ".rs")
            path.write_text(source, encoding="ascii")
            status, raw = self.run("api-" + name, [
                self.toolchain.build_command("rustc"), "--edition=2021", "--crate-type=lib", "--emit=metadata", "--error-format=json",
                "-L", "dependency=" + str(metadata.parent), "--extern", "factory_ide=" + str(metadata),
                "-o", self.work / (name + ".rmeta"), path,
            ], API_SECONDS)
            require(not status.problem and ((status.exit == 0) == (name == "public")))
            receipts[name] = {"exit": status.exit, "seconds": status.seconds}
            if name == "private":
                receipts[name]["expectedErrors"] = private_api_errors(raw)
        return {"metadata": expected, "surface": receipts}

    def tests(self, step, output, selectors=(), *, ceiling=SUITE_SECONDS, serial=False, native=False, minimum=None):
        path, expected = output
        require(digest(path) == expected)
        command = [path, *selectors, "--show-output"]
        if serial:
            command.append("--test-threads=1")
        status, raw = self.run(step, command, ceiling)
        failure = next((name for name in FAILURES if ("ASF_R17_FAILURE:" + name).encode("ascii") in raw), None)
        try:
            require(status.exit == 0 and not status.problem)
            summary = RESULT.findall(raw)
            require(len(summary) == 1)
            passed, ignored = map(int, summary[0])
            require(passed >= (minimum or 1))
            if selectors:
                require(passed == len(selectors))
                require(all(f"test {test} ... ok".encode("ascii") in raw for test in selectors))
            evidence = {"binarySha256": expected, "passed": passed, "ignored": ignored, "native": None}
            if native:
                require(f"test {NATIVE} ... ok".encode("ascii") in raw)
                evidence["native"] = native_receipt(raw)
                runner = self.rows.get("runner", {}).get("evidence")
                if runner is not None:
                    require(evidence["native"]["native_sha256"] == runner["nativeShellSha256"])
            if step.startswith("ide-library-"):
                require(all(f"test native_acceptance::{needed} ... ok".encode("ascii") in raw
                            for needed in ("missing_parent_sentinel_fails_before_launch", "marker_and_proof_controls_are_exact")))
            if step.startswith("ide-services-"):
                require(b"test native_development_terminal_io_resize_reconnect_and_cleanup ... ok" in raw)
            return "PASS", "OBSERVED", status, evidence
        except (ValueError, KeyError, TypeError):
            category = failure or ("DEADLINE" if status.problem == "TIMEOUT" else "TEST_OR_RECEIPT_FAILED")
            return "FAIL", category, status, {"binarySha256": expected}

    def schedule(self, step, outputs, key, *args, **kwargs):
        if key not in outputs:
            self.row(step, "BLOCKED", "TEST_BUILD_PREREQUISITE")
        elif kwargs.get("native") and any(row["classification"] == "CREDENTIAL_LEAK" for row in self.rows.values()):
            self.row(step, "BLOCKED", "CREDENTIAL_SECURITY_PREREQUISITE")
        else:
            try:
                self.row(step, *self.tests(step, outputs[key], *args, **kwargs))
            except (OSError, ValueError, TypeError):
                self.row(step, "FAIL", "EXECUTION_PROVENANCE_OR_DEADLINE")

    def contention(self, outputs):
        if "factory_ide" not in outputs or any(row["classification"] == "CREDENTIAL_LEAK" for row in self.rows.values()):
            for step in CONTENTION:
                self.row(step, "BLOCKED", "TEST_OR_CREDENTIAL_PREREQUISITE")
            return

        def replay(step):
            started = time.monotonic()
            try:
                row = self.tests(step, outputs["factory_ide"], (NATIVE,), ceiling=REPLAY_SECONDS, native=True)
            except (OSError, ValueError, TypeError):
                row = ("FAIL", "EXECUTION_PROVENANCE_OR_DEADLINE", None, None)
            return started, time.monotonic(), row

        with ThreadPoolExecutor(max_workers=3) as pool:
            observations = list(pool.map(replay, CONTENTION))
        overlapped = max(begin for begin, _, _ in observations) < min(end for _, end, _ in observations)
        for step, (_, _, row) in zip(CONTENTION, observations, strict=True):
            if row[0] == "PASS":
                row[3]["contended"] = overlapped
                if not overlapped:
                    row = ("FAIL", "CONTENTION_NOT_OBSERVED", row[2], row[3])
            self.row(step, *row)

    def execute(self, runner_env):
        self.process("source", self.source, runner_env)
        if self.rows["source"]["state"] == "PASS":
            self.process("runner", self.runner, runner_env)
        else:
            self.row("runner", "BLOCKED", "SOURCE_PREREQUISITE")
        if all(self.rows[name]["state"] == "PASS" for name in ("source", "runner")):
            outputs = self.build(False)
            release = self.build(True)
        else:
            self.row("locked-test-build", "BLOCKED", "SOURCE_OR_RUNNER_PREREQUISITE")
            self.row("release-check", "BLOCKED", "SOURCE_OR_RUNNER_PREREQUISITE")
            outputs, release = {}, {}
        if "factory_ide" in release:
            self.process("release-api-isolation", self.release_api, release["factory_ide"])
        else:
            self.row("release-api-isolation", "BLOCKED", "RELEASE_METADATA_PREREQUISITE")
        for mode in ("serial", "normal"):
            self.schedule("ide-library-" + mode, outputs, "factory_ide", serial=mode == "serial", native=True)
            self.schedule("ide-services-" + mode, outputs, "services", serial=mode == "serial", ceiling=SERVICES_SECONDS, minimum=4)
        for step in FRESH:
            self.schedule(step, outputs, "factory_ide", (NATIVE,), ceiling=REPLAY_SECONDS, native=True)
        self.contention(outputs)
        self.schedule("cursor-stream", outputs, "terminal_stream", minimum=6)
        self.schedule("runtime-terminal", outputs, "factory_runtime", RUNTIME_TESTS, ceiling=CONTROL_SECONDS)
        self.schedule("process-supervision", outputs, "factory_proc", serial=True, ceiling=CONTROL_SECONDS, minimum=11)
        self.row(HISTORICAL, "BLOCKED", "AMBIENT_DISCOVERY_AND_KNOWN_FOLDER_UNVERIFIED")
        return summarize(self.rows)


def cargo_outputs(raw, target, release):
    expected = {"factory_ide": TESTS["factory_ide"]} if release else TESTS
    found = {}
    for line in raw.splitlines():
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if record.get("reason") != "compiler-artifact":
            continue
        compiled = record["target"]
        name = compiled["name"]
        if name not in expected or Path(compiled["src_path"]).resolve() != (ROOT / expected[name]).resolve():
            continue
        if release and record["profile"]["test"] is False:
            candidates = [Path(path) for path in record["filenames"] if path.endswith(".rmeta")]
        elif not release and record["profile"]["test"] is True:
            candidates = [Path(record["executable"])]
        else:
            continue
        require(name not in found and len(candidates) == 1)
        path = candidates[0]
        require(path.is_absolute() and not is_link(path.lstat()) and path.resolve(strict=True).is_relative_to(target.resolve(strict=True)))
        found[name] = (path, digest(path))
    require(set(found) == set(expected))
    return found


def summarize(rows):
    require(tuple(rows) == EXPECTED and rows[HISTORICAL]["state"] == "BLOCKED")
    passed = all(row["state"] == "PASS" for name, row in rows.items() if name != HISTORICAL)
    return {"kind": "aggregate", "source": CANDIDATE, "total": len(rows),
            "pass": sum(row["state"] == "PASS" for row in rows.values()),
            "result": "PASS" if passed else "FAIL", "historicalAcceptance": "BLOCKED"}


def main():
    runner_env = dict(os.environ)
    env = child_environment(runner_env)
    try:
        with tempfile.TemporaryDirectory(prefix="asf-d19-") as directory:
            work = Path(directory).resolve()
            target = work / "target"
            lane = Lane(work, env, target)
            result = lane.execute(runner_env)
        result.update({"diagnostic": lane.head, "wallSeconds": round(time.monotonic() - lane.started, 3),
                       "privateWorkspaceRemoved": not work.exists()})
        require(result["privateWorkspaceRemoved"] and result["wallSeconds"] <= DRIVER_SECONDS)
        print(json.dumps(result, ensure_ascii=True, allow_nan=False, separators=(",", ":")), flush=True)
        return 0 if result["result"] == "PASS" else 1
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        print('{"kind":"driver-error","classification":"EVIDENCE_OR_CLEANUP_INCOMPLETE"}', flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
