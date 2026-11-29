"""Run one exact-source, Windows-only diagnostic campaign with explicit dependencies."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/v2_p14"))
from ci_artifacts import directory
from ci_capture import capture
from ci_privacy import JSON_LIMIT, MEMBER_LIMIT, OID, SHA256, PrivacyError, bounded_read, digest, is_link, parse
from ci_results import test_counts
from ci_rust import CORE_POLICY_TEST, CORE_QUOTA_TEST, CORE_SCREENING_TEST, SCREENING_TEST, SETTINGS_TEST, SHUTDOWN_TEST, declared_tests

import d10_receipts as proof

PRODUCT = "411efaa83b0594cd8784af15afafaf5897f29627"
REF = "refs/heads/codex/v2-p14-d10-diagnostics"
TARGET = "x86_64-pc-windows-msvc"
ADDED = (".github/workflows/p14-d10.yml", "scripts/diagnostics/d10_receipts.py",
         "scripts/diagnostics/p14_d10.py", "scripts/diagnostics/p14_d10_coverage.test.mjs",
         "scripts/diagnostics/test_p14_d10.py")
API = ("factory-api", "memory")
CORE = ("factory-core", "memory_context")
RUNTIME = ("factory-runtime", "lifecycle")
RESUME = "p11_resume_selects_current_memory_without_resurrecting_deleted_context"
RELATED = ("factory-files", "factory-memory", "factory-agent", "factory-policy")
GROUPS = {
    "a-api": ("api-build", "api-serial", "api-normal"),
    "b-core": ("core-build", "core-serial", "core-normal"),
    "c-core-contamination": ("quota-metadata", "quota-content", "policy-metadata", "policy-content"),
    "d-components": (*RELATED, "runtime-build", "runtime-resume", "runtime-contamination"),
    "e-api-lifecycle": ("api-setting-replay", "api-shutdown-replay", "api-child-failure"),
}
STOP_CODES = {"INTERRUPTED", "OUTPUT_LIMIT", "SCREENING_ERROR", "TIMEOUT"}
TEST_ARGS = ["cargo", "test", "--locked", "-j", "1"]
TEST_PATH = "crates/{}/tests/{}.rs"
META_ENV = "ASF_FIXTURE_SYNTHETIC_PARENT_TOKEN"


def git(*args):
    return subprocess.run(["git", "--no-replace-objects", *args], cwd=ROOT, capture_output=True,
                          check=True, timeout=30).stdout


def checkout():
    head = git("rev-parse", "HEAD").decode("ascii").strip()
    proof.need(OID.fullmatch(head) and git("rev-list", "--parents", "-n", "1", head).split() ==
               [head.encode("ascii"), PRODUCT.encode("ascii")])
    proof.need(git("diff", "--name-status", "--no-renames", "-z", PRODUCT, head) ==
               b"".join(b"A\0" + name.encode("ascii") + b"\0" for name in ADDED))
    proof.need(not git("status", "--porcelain=v1", "--untracked-files=normal"))
    return head


def provenance(head, env):
    run = env.get("GITHUB_RUN_ID", "")
    proof.need(env.get("GITHUB_REPOSITORY_ID") == "1331414491" and env.get("GITHUB_EVENT_NAME") == "push"
               and env.get("GITHUB_REF") == REF and env.get("GITHUB_SHA") == head
               and env.get("GITHUB_JOB") == "windows" and env.get("GITHUB_RUN_ATTEMPT") == "1"
               and re.fullmatch(r"[1-9][0-9]{0,14}", run))
    return {"source": head, "productSource": PRODUCT, "runId": int(run), "attempt": 1, "target": TARGET}


def row(step, state, reason, *, exit_code=None, seconds=None, evidence=None):
    return {"step": step, "state": state, "classification": reason, "exit": exit_code,
            "seconds": seconds, "evidence": evidence or {}}


def blocked(step, reason):
    return row(step, "BLOCKED", reason)


def passed(result):
    if (type(result) is not dict or set(result) != {"step", "state", "classification", "exit", "seconds", "evidence"}
            or result["state"] != "PASS" or result["classification"] != "PASS"
            or type(result["step"]) is not str or type(result["exit"]) is not int
            or result["exit"] != (101 if result["step"] == "api-child-failure" else 0)
            or type(result["seconds"]) not in (int, float) or not 0 <= result["seconds"] <= 3000
            or type(result["evidence"]) is not dict):
        return False
    step, body = result["step"], result["evidence"]
    if step == "native-target":
        return set(body) == {"nativeTargetVerified"} and body["nativeTargetVerified"] is True
    if step in RELATED:
        return (set(body) == {"passed", "failed", "ignored", "tests"}
                and all(type(value) is int and value >= 0 for value in body.values()) and body["passed"] > 0
                and body["failed"] == 0 and body["tests"] == body["passed"] + body["ignored"])
    if not isinstance(binary_sha := body.get("binarySha256"), str) or not SHA256.fullmatch(binary_sha):
        return False
    suite = API if step.startswith("api-") else RUNTIME if step.startswith("runtime-") else CORE
    if body.get("suite") != "/".join(suite):
        return False
    if step.endswith("-build"):
        return (set(body) == {"binarySha256", "suite", "testSourceSha256"}
                and isinstance(source_sha := body["testSourceSha256"], str) and SHA256.fullmatch(source_sha) is not None)
    cases, counts = body.get("cases"), body.get("counts")
    diagnostic_failure = step == "api-child-failure"
    fields = {"cases", "counts", "binarySha256", "suite"} | ({"childFailurePropagated"} if diagnostic_failure else set())
    expected = 7 if step in {"api-serial", "api-normal", "core-serial", "core-normal"} else 1
    return (set(body) == fields and type(cases) is dict and len(cases) == expected and
            type(counts) is dict and all(type(value) is int for value in counts.values()) and counts ==
            {"passed": 0 if diagnostic_failure else expected, "failed": 1 if diagnostic_failure else 0, "ignored": 0}
            and (not diagnostic_failure or body["childFailurePropagated"] is True)
            and all(type(case) is dict and case.get("state") == ("FAILED" if diagnostic_failure else "ok")
                    for case in cases.values()))


def aggregate(results):
    if type(results) is not dict or set(results) != set(GROUPS):
        return False
    return all(type(items) is list and len(items) == len(GROUPS[group]) and
               all(passed(result) and result["step"] == name for result, name in zip(items, GROUPS[group], strict=True))
               for group, items in results.items())


@dataclass(frozen=True)
class Executable:
    path: Path
    sha256: str


def executable_digest(path):
    before = path.lstat()
    proof.need(not is_link(before) and stat.S_ISREG(before.st_mode) and before.st_nlink == 1
               and 0 < before.st_size <= MEMBER_LIMIT)
    with path.open("rb") as handle:
        raw = handle.read(before.st_size + 1)
        after = os.fstat(handle.fileno())
        # Windows derives executable permission bits from the path suffix.
        # An open descriptor may omit those bits while naming the same file.
        fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_nlink")
        proof.need(not is_link(after) and stat.S_ISREG(after.st_mode) and len(raw) == before.st_size
                   and all(getattr(before, key) == getattr(after, key) for key in fields))
    return digest(raw)


class Lane:
    def __init__(self, folder, target_dir=None, environment=None):
        self.folder = folder
        self.target_dir = target_dir if target_dir is not None else ROOT / "target"
        self.env = dict(os.environ if environment is None else environment)
        self.env.update(CARGO_TARGET_DIR=str(self.target_dir), ASF_P14_PUBLIC_CI="1", PYTHONUTF8="1", NO_COLOR="1")
        for name in ("ASF_MEMORY_INTEGRATION_CHILD", "ASF_MEMORY_FIXTURE_CHILD", "RUST_TEST_THREADS"):
            self.env.pop(name, None)
        self.deadline = time.monotonic() + 3000

    def run(self, step, argv, ceiling, project, *, cwd=ROOT, env=None):
        available = self.deadline - time.monotonic()
        if available <= 0:
            return blocked(step, "TIME_BUDGET")
        log = self.folder / (step + ".log")
        result = capture(argv, log, cwd=cwd, environment=self.env if env is None else env,
                         timeout=min(available, ceiling))
        if result.problem:
            return row(step, "FAIL", result.problem if result.problem in STOP_CODES else "UNKNOWN",
                       exit_code=result.exit, seconds=result.seconds)
        try:
            state, reason, evidence = project(bounded_read(log, 16 * 1024 * 1024), result.exit)
        except (OSError, KeyError, TypeError, AttributeError, ValueError):
            state, reason, evidence = "FAIL", "INCOMPLETE_EVIDENCE", {}
        return row(step, state, reason, exit_code=result.exit, seconds=result.seconds, evidence=evidence)

    def host(self):
        return self.run("native-target", [sys.executable, "-B", "scripts/v2_p14/package.py", "host",
                                         "--target", TARGET], 40,
                        lambda _, status: ("PASS", "PASS", {"nativeTargetVerified": True}) if not status
                        else ("FAIL", "HOST_FAILURE", {}))

    def build(self, step, suite):
        package, target = suite
        path = ROOT / TEST_PATH.format(*suite)
        exe = None

        def project(raw, status):
            nonlocal exe
            if status:
                return "FAIL", "COMPILATION_FAILURE", {}
            candidates = []
            for line in raw.splitlines():
                if not line.startswith(b"{"):
                    continue
                value = parse(line)
                item = value.get("target", {})
                if (value.get("reason") == "compiler-artifact" and item.get("name") == target
                        and item.get("kind") == ["test"] and value.get("profile", {}).get("test") is True):
                    proof.need(Path(item["src_path"]) == path)
                    candidates.append(Path(value["executable"]))
            (candidate,) = candidates
            deps = self.target_dir / "debug/deps"
            proof.need(candidate.parent == deps and re.fullmatch(target + r"-[a-f0-9]{16}\.exe", candidate.name))
            for folder in (self.target_dir, self.target_dir / "debug", deps):
                directory(folder)
            exe = Executable(candidate, executable_digest(candidate))
            return "PASS", "PASS", {"binarySha256": exe.sha256, "suite": f"{package}/{target}",
                                    "testSourceSha256": digest(bounded_read(path, JSON_LIMIT))}

        receipt = self.run(step, [*TEST_ARGS, "-p", package, "--test", target, "--no-run", "--message-format=json"],
                           960, project)
        return receipt, exe if passed(receipt) else None

    def case(self, step, suite, exe, *, selector=None, serial=False, environment=None, expected=None, negative=False):
        if exe is None:
            return blocked(step, "EXECUTABLE_UNAVAILABLE")
        package, target = suite
        names = {selector} if selector else declared_tests(
            bounded_read(ROOT / TEST_PATH.format(*suite), JSON_LIMIT).decode("utf-8"))
        proof.need(bool(names))
        try:
            proof.need(exe.sha256 == executable_digest(exe.path))
        except (OSError, ValueError):
            return blocked(step, "EXECUTABLE_UNAVAILABLE")

        def project(raw, status):
            report = proof.libtest(raw, package, target, names, status)
            if negative:
                success = proof.negative_fixture(report, status)
                report["childFailurePropagated"] = success
            else:
                success = not status and report["counts"] == {"passed": len(names), "failed": 0, "ignored": 0}
                if expected:
                    success = success and proof.success_cases(report, expected)
            if success and expected:
                for scope in expected.keys() & proof.API_ASSERTIONS.keys():
                    report["cases"][scope[2]]["passedFrozenAssertions"] = proof.API_ASSERTIONS[scope]
            report.update({"suite": f"{package}/{target}", "binarySha256": exe.sha256})
            return ("PASS", "PASS", report) if success else ("FAIL", "TEST_FAILURE" if status else "INCOMPLETE_EVIDENCE", report)

        args = [str(exe.path), "--show-output", *([selector, "--exact"] if selector else [])]
        if serial:
            args.append("--test-threads=1")
        return self.run(step, args, 60 if selector else 380, project,
                        cwd=ROOT / "crates" / package, env=environment)

    def component(self, package):
        recipe = [*TEST_ARGS, "-p", package]

        def project(raw, status):
            counts = test_counts(recipe, raw, status)
            ok = not status and counts.get("passed", 0) > 0 and not counts.get("failed")
            return ("PASS", "PASS", counts) if ok else ("FAIL", "TEST_FAILURE" if status else "INCOMPLETE_EVIDENCE", counts)

        return self.run(package, recipe, 480, project)

    def contaminated(self, fixture):
        return {**self.env, META_ENV: fixture}


def screened(rows, test, expected=None):
    """Credit an actual security test result even if another case failed."""
    cases = [item.get("evidence", {}).get("cases", {}).get(test, {}) for item in rows]
    return len(cases) == 2 and all(case.get("state") == "ok" and not case.get("checkpoints")
                                   and (expected is None or case.get("observations") == expected) for case in cases)


def campaign(lane, emit):
    results = {}

    def finish(group, items):
        proof.need(tuple(item["step"] for item in items) == GROUPS[group])
        results[group] = items
        emit(group, all(passed(item) for item in items), items)

    api_build, api = lane.build("api-build", API)
    api_rows = [lane.case("api-serial", API, api, serial=True), lane.case("api-normal", API, api)]
    finish("a-api", [api_build, *api_rows])

    core_build, core = lane.build("core-build", CORE)
    core_rows = [lane.case("core-serial", CORE, core, serial=True, expected=proof.CORE_SUCCESS),
                 lane.case("core-normal", CORE, core, expected=proof.CORE_SUCCESS)]
    finish("b-core", [core_build, *core_rows])

    if core and screened(core_rows, CORE_SCREENING_TEST[2], proof.CORE_SUCCESS[CORE_SCREENING_TEST]):
        core_replay = [
            lane.case(name, CORE, core, selector=test[2], serial=True, environment=lane.contaminated(fixture),
                      expected={test: proof.CORE_SUCCESS[test]})
            for name, test, fixture in (
                ("quota-metadata", CORE_QUOTA_TEST, "repository_file"), ("quota-content", CORE_QUOTA_TEST, "QUOTA_CODEX_FIXTURE"),
                ("policy-metadata", CORE_POLICY_TEST, "repository_file"), ("policy-content", CORE_POLICY_TEST, "repository adapters"),
            )
        ]
    else:
        reason = "SCREENING_PREREQUISITE" if core else "EXECUTABLE_UNAVAILABLE"
        core_replay = [blocked(name, reason) for name in GROUPS["c-core-contamination"]]
    finish("c-core-contamination", core_replay)

    components = [lane.component(package) for package in RELATED]
    runtime_build, runtime = lane.build("runtime-build", RUNTIME)
    finish("d-components", [*components, runtime_build,
                            lane.case("runtime-resume", RUNTIME, runtime, selector=RESUME, serial=True),
                            lane.case("runtime-contamination", RUNTIME, runtime, selector=RESUME, serial=True,
                                      environment=lane.contaminated("require fresh verification"))])

    if api and screened(api_rows, SCREENING_TEST[2]):
        contaminated = lane.contaminated("repository adapters")
        invalid = lane.folder / "invalid-temp-directory"
        invalid.touch(exist_ok=False)
        lifecycle = [lane.case(name, API, api, selector=test[2], serial=True, environment=contaminated,
                               expected={test: proof.API_SUCCESS[test]})
                     for name, test in (("api-setting-replay", SETTINGS_TEST), ("api-shutdown-replay", SHUTDOWN_TEST))]
        lifecycle.append(lane.case("api-child-failure", API, api, selector=SETTINGS_TEST[2], serial=True, negative=True,
                                   environment={**contaminated, **dict.fromkeys(("TMP", "TEMP", "TMPDIR"), str(invalid))}))
    else:
        reason = "SCREENING_PREREQUISITE" if api else "EXECUTABLE_UNAVAILABLE"
        lifecycle = [blocked(name, reason) for name in GROUPS["e-api-lifecycle"]]
    finish("e-api-lifecycle", lifecycle)
    return results


def runner_folder():
    folder = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    for name in ("asf-p14", "private", "d10"):
        folder = folder / name
        folder.mkdir(exist_ok=name != "d10", mode=0o700)
        directory(folder)
    return folder


def emit(event, identity, **details):
    print(json.dumps({"event": event, "identity": identity, **details}, ensure_ascii=True,
                     separators=(",", ":"), allow_nan=False), flush=True)


def main():
    identity = None
    try:
        os.umask(0o077)
        head = checkout()
        identity = provenance(head, os.environ)
        proof.need(os.name == "nt" and platform.machine().lower() in {"amd64", "x86_64"})
        lane = Lane(runner_folder())
        host = lane.host()
        emit("preflight", identity, success=passed(host), receipt=host)
        if not passed(host):
            return 1
        results = campaign(lane, lambda group, success, items: emit("group", identity, group=group,
                                                                    success=success, receipts=items))
        proof.need(checkout() == head)
        success = aggregate(results)
        emit("aggregate", identity, success=success, groups={key: all(passed(item) for item in rows)
                                                             for key, rows in results.items()})
        return 0 if success else 1
    except (OSError, PrivacyError, ValueError, subprocess.SubprocessError):
        emit("diagnostic-error", identity, success=False, classification="INCOMPLETE_EVIDENCE")
        return 1


if __name__ == "__main__":
    sys.exit(main())
