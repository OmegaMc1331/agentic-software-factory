"""Run the two private-capture D9.1 lanes for the exact diagnostic checkout."""

import json
import os
from pathlib import Path
import platform
import re
import signal
import stat
import subprocess
import sys
import time
import tomllib
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/v2_p14"))
import ci
from ci_artifacts import Source, directory
from ci_capture import MAX_LOG, capture
from ci_diagnostic_binary import Failure, StagingError, directory_fd, read_receipt, signature, stage
from ci_privacy import JSON_LIMIT, MEMBER_LIMIT, OID, PrivacyError, SHA256, bounded_read, digest, encode, is_link, parse
from ci_python import checkout_contracts, contract_selector
from ci_results import ANSI, count, count_duration
from ci_rust import SETTINGS_TEST, SHUTDOWN_TEST, declared_tests
from run import MODES, tracked_fingerprint

import d9_receipts as receipts


PRODUCT = "b28e3329c0ba91935d01821e9361e6deb804c512"
REF = "refs/heads/codex/v2-p14-d9-diagnostics"
ADDED = {
    ".github/workflows/p14-d9.yml",
    "scripts/diagnostics/p14_d9_1.py",
    "scripts/diagnostics/d9_receipts.py",
    "scripts/diagnostics/d9_firefox.mjs",
    "scripts/diagnostics/p14_d9_1_coverage.test.mjs",
    "scripts/diagnostics/test_p14_d9_1.py",
}
PLANS = {
    "windows": ("preflight", "host", "windows-suites", "windows-lifecycle"),
    "firefox": ("preflight", "host", "linux-contracts", "linux-launcher", "frontend", "build", "stage",
                "firefox-install", "firefox-full", "firefox-keyboard"),
}
TARGETS = {"windows": ("Windows", "x86_64-pc-windows-msvc"), "firefox": ("Linux", ci.LINUX)}
SAFE_FAILURES = {
    "TIMEOUT", "INTERRUPTED", "OUTPUT_LIMIT", "SCREENING_ERROR", "PRIVACY_SCREEN_FAILURE", "INCOMPLETE_EVIDENCE",
    "PROCESS_FAILURE", "TEST_FAILURE", "DEPENDENCY_FAILURE", "BUILD_FAILURE", "RESOURCE_EXHAUSTION", "CONTRACT_ERROR",
}
MEMORY_SOURCE = "crates/factory-api/tests/memory.rs"
SECURITY_CASE = "source_screening_classifies_synthetic_matches_without_disclosing_inputs"
FIREFOX_HELPER = "scripts/diagnostics/d9_firefox.mjs"


class Failed(Exception):
    def __init__(self, category, exit_code, **details):
        super().__init__("Diagnostic command did not qualify")
        self.category = category if category in SAFE_FAILURES else "PROCESS_FAILURE"
        self.exit_code = exit_code if type(exit_code) is int and -(2 ** 31) <= exit_code < 2 ** 32 else 1
        self.details = details


def git(*args):
    return subprocess.run(["git", "--no-replace-objects", *args], cwd=ROOT, capture_output=True,
                          check=True, timeout=30).stdout


def source_identity(root):
    # Capture Git stderr as well as stdout. A checkout error may contain runner paths.
    receipts.need(root == ROOT)
    sha, tree, epoch = git("show", "-s", "--format=%H%n%T%n%ct", "HEAD").decode("ascii").splitlines()
    receipts.need(OID.fullmatch(sha) and OID.fullmatch(tree) and re.fullmatch(r"[1-9][0-9]{0,10}", epoch))
    version = tomllib.loads(bounded_read(root / "Cargo.toml", JSON_LIMIT).decode())["workspace"]["package"]["version"]
    return Source(sha, tree, int(epoch), version)


def provenance(source, env, system):
    job = env.get("GITHUB_JOB")
    run = env.get("GITHUB_RUN_ID", "")
    attempt = env.get("GITHUB_RUN_ATTEMPT", "")
    receipts.need(job in TARGETS and system == TARGETS[job][0] and env.get("GITHUB_EVENT_NAME") == "push"
                  and env.get("GITHUB_REPOSITORY_ID") == "1331414491" and env.get("GITHUB_REF") == REF
                  and OID.fullmatch(source.commit) and env.get("GITHUB_SHA") == source.commit
                  and source.version == "2.0.0-rc.11"
                  and re.fullmatch(r"[1-9][0-9]{0,14}", run) and attempt == "1")
    return {"productSource": PRODUCT, "diagnosticSource": source.commit, "runId": int(run),
            "attempt": int(attempt), "job": job, "target": TARGETS[job][1]}


def check_checkout(source):
    receipts.need(git("rev-list", "--parents", "-n", "1", source.commit).split() ==
                  [source.commit.encode("ascii"), PRODUCT.encode("ascii")])
    changed = git("diff", "--name-status", "--no-renames", "-z", PRODUCT, source.commit)
    receipts.need(changed == b"".join(b"A\0" + name.encode("ascii") + b"\0" for name in sorted(ADDED))
                  and not git("status", "--porcelain=v1", "--untracked-files=normal"))


def prior_steps(plan, step, path, identity):
    for name in plan[:plan.index(step)]:
        receipts.need(bounded_read(path / f"{name}.json", JSON_LIMIT) == encode(passed(identity, name)))


def passed(identity, step):
    return {"identity": identity, "step": step, "classification": "PASS", "exit": 0}


def write_receipt(file, value):
    with file.open("xb") as sink:
        sink.write(encode(value))


class Lane:
    def __init__(self, source, identity, out):
        self.source = source
        self.target = identity["target"]
        self.path = out
        self.private = out.parent
        self.env = {**os.environ, "ASF_P14_PUBLIC_CI": "1", "PYTHONUTF8": "1", "NO_COLOR": "1",
                    "PLAYWRIGHT_BROWSERS_PATH": str(out / "browsers")}
        self.env.pop("ASF_MEMORY_INTEGRATION_CHILD", None)

    def qualification(self, step):
        # The original runner and its projector still own build and test capture.
        saved = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = self.env["PLAYWRIGHT_BROWSERS_PATH"]
        try:
            value = ci.run(SimpleNamespace(step=step, target=self.target, engine="firefox"), self.source)
        finally:
            if saved is None:
                os.environ.pop("PLAYWRIGHT_BROWSERS_PATH", None)
            else:
                os.environ["PLAYWRIGHT_BROWSERS_PATH"] = saved
        if ci.result_exit(value):
            raise Failed(value["classification"], value["exit"], **fixed_failures(value))
        return value

    def command(self, label, argv, timeout, *, cwd=ROOT, env=None, limit=MAX_LOG):
        log = self.path / f"{label}.log"
        result = capture(argv, log, cwd=cwd, environment=self.env if env is None else env, timeout=timeout, limit=limit)
        if result.problem:
            raise Failed(result.problem, result.exit)
        return result, bounded_read(log, limit)

    def host(self):
        receipt = self.qualification("host")
        return {"nativeTargetVerified": True, "commandExit": receipt["exit"], "commandSeconds": count_duration(receipt["seconds"])}

    def windows_suites(self):
        scanned = self.qualification("d9-memory")
        inventory = declared_tests(bounded_read(ROOT / MEMORY_SOURCE, JSON_LIMIT).decode("utf-8"))
        receipts.need(len(inventory) == 7 and {SECURITY_CASE, SETTINGS_TEST[2], SHUTDOWN_TEST[2]} <= set(inventory))
        commands = scanned["commands"]
        receipts.need(len(commands) == len(MODES["d9-memory"]))
        for index in (1, 2):
            raw = bounded_read(self.private / f"d9-memory-{index}.log", MAX_LOG)
            names = re.findall(rb"(?m)^test ([a-z0-9_]+) \.\.\. ok\r?$", ANSI.sub(b"", raw))
            receipts.need(len(names) == 7 and {name.decode("ascii") for name in names} == set(inventory)
                          and commands[index - 1]["passed"] == 7)
        return {"suite": "factory-api/memory", "serialPassed": commands[0]["passed"], "concurrentPassed": commands[1]["passed"],
                "credentialControlTest": SECURITY_CASE, "credentialControlPassedInBothModes": True,
                "components": [command_counts(row) for row in commands]}

    def windows_lifecycle(self):
        executable = memory_executable(self.private, self.source)
        clean = {**self.env, "ASF_MEMORY_SYNTHETIC_PARENT_TOKEN": "repository adapters"}
        path = self.path / "invalid-temp-directory"
        path.touch(exist_ok=False)
        invalid = {**clean, **dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(path))}
        observed = []
        for label, scope, env, negative in (("settings", SETTINGS_TEST, clean, False), ("extractor", SHUTDOWN_TEST, clean, False),
                                            ("child-failure", SETTINGS_TEST, invalid, True)):
            run, raw = self.command(label, [str(executable), scope[2], "--exact", "--show-output", "--test-threads=1"],
                                    45, cwd=ROOT / "crates/factory-api", env=env, limit=JSON_LIMIT)
            if run.exit != (101 if negative else 0):
                raise Failed("TEST_FAILURE", run.exit, **receipts.memory_failure(raw, scope, run.exit))
            case = receipts.memory_case(raw, scope, run.exit, child_failure=negative)
            observed.append({**case, "seconds": count_duration(run.seconds)})
        return {"cases": observed, "frozenTestSha256": digest(bounded_read(ROOT / MEMORY_SOURCE, JSON_LIMIT))}

    def linux_contracts(self):
        result = self.qualification("contracts")
        selector = ("scripts/v2_p14", "test_*.py")
        commands = MODES["contracts"]
        index, = [i for i, command in enumerate(commands, 1) if contract_selector(command) == selector]
        raw = bounded_read(self.private / f"contracts-{index}.log", MAX_LOG)
        cases = receipts.python_contracts(raw, checkout_contracts(ROOT, selector))
        observed = result["commands"][index - 1]
        receipts.need(observed["exit"] == 0 and observed["tests"] == cases["tests"])
        return {**cases, "contractCommands": [command_counts(row) for row in result["commands"]],
                "pythonSeconds": count_duration(observed["seconds"])}

    def linux_launcher(self):
        run, raw = self.command("launcher-regressions", ["node", "--test", "--test-reporter=tap", receipts.LAUNCHER], 45)
        if run.exit:
            raise Failed("TEST_FAILURE", run.exit)
        return {**receipts.launcher_contracts(raw), **receipts.timed(run)}

    def frontend(self):
        return {step: count_duration(self.qualification(step)["seconds"]) for step in ("install-npm", "npm-ci", "frontend-build")}

    @property
    def build_record(self):
        return self.private / "build-results.json"

    def build(self):
        result = self.qualification("build")
        file = ROOT / "target/release/factory"
        size, binary = read_receipt(self.build_record, self.source.commit, tracked_fingerprint(), file)
        return {"buildReceiptSha256": digest(bounded_read(self.build_record, JSON_LIMIT)), "binarySha256": binary,
                "binaryBytes": size, "lockedReleaseBuild": True, "seconds": count_duration(result["seconds"])}

    def stage(self):
        original = ROOT / "target/release/factory"
        observed = source_file_stat(original)
        receipt = digest(bounded_read(self.build_record, JSON_LIMIT))
        staged_dir = self.path / "staged"
        staged_dir.mkdir(mode=0o700)
        fingerprint = tracked_fingerprint()
        staged = stage(ROOT, self.build_record, self.source.commit, fingerprint, staged_dir)
        receipts.need(signature(observed) == signature(source_file_stat(original))
                      and receipt == digest(bounded_read(self.build_record, JSON_LIMIT)))
        env = {**self.env, "ASF_P13_BINARY": str(staged.path), "ASF_P13_BINARY_VERIFICATION": json.dumps(staged.identity)}
        run, raw = self.command("descriptor-probe", ["node", FIREFOX_HELPER, "probe"], 20, env=env, limit=JSON_LIMIT)
        if run.exit:
            raise Failed("PRIVACY_SCREEN_FAILURE", run.exit, stageFailure="DESCRIPTOR_PROBE")
        proof = receipts.executable_proof(parse(raw), staged.identity)
        write_receipt(self.path / "binary-identity.json", staged.identity)
        return {**proof, "buildReceiptSha256": receipt, "diagnosticFingerprint": fingerprint,
                "sourceLinkCount": "single" if observed.st_nlink == 1 else "multiple", "independentDestination": True,
                "singleLinkDestination": True, "digestMatched": True, "binaryPrivacyPassed": True,
                "probeSeconds": count_duration(run.seconds)}

    def firefox_install(self):
        self.qualification("d9-firefox-install")
        run, raw = self.command("installed-browser-identity", ["node", FIREFOX_HELPER, "installed"], 20, limit=JSON_LIMIT)
        if run.exit:
            raise Failed("DEPENDENCY_FAILURE", run.exit)
        return {**receipts.browser_identity(parse(raw)), "identityExit": run.exit, "identitySeconds": count_duration(run.seconds)}

    def firefox_journey(self, mode):
        identity = parse(bounded_read(self.path / "binary-identity.json", JSON_LIMIT))
        receipts.need(type(identity) is dict and set(identity) == {"sha256", "bytes", "dev", "ino"}
                      and type(identity["bytes"]) is int and 0 < identity["bytes"] <= MEMBER_LIMIT
                      and isinstance(identity["sha256"], str) and SHA256.fullmatch(identity["sha256"])
                      and all(type(identity[key]) is str and re.fullmatch(r"[0-9]{1,24}", identity[key]) for key in ("dev", "ino")))
        output = self.path / mode
        env = {**self.env, "ASF_P13_BINARY": str(self.path / "staged/factory"),
               "ASF_P13_BINARY_VERIFICATION": json.dumps(identity), "ASF_P13_OUTPUT": str(output),
               "ASF_BROWSER_ENGINE": "firefox", "ASF_P13_JOURNEY": mode}
        run, _ = self.command("journey-" + mode, ["node", "scripts/v2_p13/browser.mjs"], 900, env=env)
        file = output / "results.json"
        if run.exit and not file.exists():
            raise Failed("PROCESS_FAILURE", run.exit)
        private = parse(bounded_read(file, JSON_LIMIT))
        report = receipts.journey(file, private, mode, identity, run.exit)
        if run.exit:
            raise Failed("PRIVACY_SCREEN_FAILURE" if report.get("assertionCode") == "STAGED_BINARY_REJECTED" else "TEST_FAILURE",
                         run.exit, **report)
        return {**report, **receipts.timed(run)}

    def firefox_full(self):
        return self.firefox_journey("full")

    def firefox_keyboard(self):
        return self.firefox_journey("keyboard")


def command_counts(row):
    fields = {key: count(row[key]) for key in ("commandIndex", "exit", "tests", "passed", "ignored") if key in row}
    return {**fields, "seconds": count_duration(row["seconds"])}


def fixed_failures(result):
    # Preserve the frozen projector's already validated diagnostics, not its private driver record.
    return {key: result[key] for key in ("commands", "partial", "minimumResourceSamples") if key in result}


def source_file_stat(path):
    with directory_fd(path.parent) as parent:
        current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
    receipts.need(stat.S_ISREG(current.st_mode) and not is_link(current) and current.st_nlink >= 1)
    return current


def memory_executable(private, source):
    record = parse(bounded_read(private / "d9-memory-results.json", JSON_LIMIT))
    raw = bounded_read(private / "d9-memory-1.log", MAX_LOG)
    receipts.need(record["sourceCommit"] == source.commit and record["testId"] == "d9-memory" and record["result"] == "PASS"
                  and record["sourceUnchanged"] is True and record["sourceFingerprint"] == tracked_fingerprint()
                  and record["commands"][0]["argv"] == MODES["d9-memory"][0] and record["commands"][0]["sha256"] == digest(raw))
    matches = []
    for line in raw.splitlines():
        if not line.startswith(b"{"):
            continue
        event = parse(line)
        target = event.get("target", {})
        if (event.get("reason") == "compiler-artifact" and target.get("kind") == ["test"] and target.get("name") == "memory"
                and Path(target["src_path"]) == ROOT / MEMORY_SOURCE and event.get("profile", {}).get("test") is True):
            matches.append(Path(event["executable"]))
    executable, = matches
    deps = ROOT / "target/debug/deps"
    receipts.need(executable.parent == deps and re.fullmatch(r"memory-[0-9a-f]{16}\.exe", executable.name))
    for folder in (ROOT / "target", ROOT / "target/debug", deps):
        directory(folder)
    info = executable.lstat()
    receipts.need(stat.S_ISREG(info.st_mode) and not is_link(info) and 0 < info.st_size <= MEMBER_LIMIT)
    return executable


def main():
    started = time.monotonic()
    name = "invalid"
    identity = None
    try:
        signal.signal(signal.SIGTERM, ci.invalidated)
        os.umask(0o077)
        os.environ.pop("ASF_MEMORY_INTEGRATION_CHILD", None)
        name, = sys.argv[1:]
        job = os.environ.get("GITHUB_JOB")
        receipts.need(name in PLANS.get(job, ()))
        source = source_identity(ROOT)
        identity = provenance(source, os.environ, platform.system())
        check_checkout(source)
        runner = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
        root = runner / "asf-p14"
        private = root / "private"
        out = private / "d9-1"
        if name == "preflight":
            for path in (root, private):
                path.mkdir(exist_ok=True, mode=0o700)
                directory(path)
            out.mkdir(mode=0o700)
        for path in (root, private, out):
            directory(path)
        prior_steps(PLANS[job], name, out, identity)
        details = {"frozenParentVerified": True} if name == "preflight" else getattr(Lane(source, identity, out), name.replace("-", "_"))()
        receipts.need(source_identity(ROOT) == source and not git("status", "--porcelain=v1", "--untracked-files=normal"))
        result = passed(identity, name)
        write_receipt(out / f"{name}.json", result)
    except StagingError as error:
        result = {"identity": identity, "step": public_step(name), "classification": "PRIVACY_SCREEN_FAILURE", "exit": 1}
        details = {"stageFailure": error.category.value if error.category in Failure else "UNKNOWN"}
    except Failed as error:
        result = {"identity": identity, "step": public_step(name), "classification": error.category, "exit": error.exit_code}
        details = error.details
    except KeyboardInterrupt:
        result = {"identity": identity, "step": public_step(name), "classification": "INTERRUPTED", "exit": 130}
        details = {}
    except Exception:
        result = {"identity": identity, "step": public_step(name), "classification": "INCOMPLETE_EVIDENCE", "exit": 1}
        details = {}
    print(json.dumps({**result, "elapsedSeconds": count_duration(time.monotonic() - started), "evidence": details},
                     separators=(",", ":"), allow_nan=False), flush=True)
    return 0 if result["classification"] == "PASS" else 1


def public_step(name):
    return name if any(name in plan for plan in PLANS.values()) else "invalid"


if __name__ == "__main__":
    sys.exit(main())
