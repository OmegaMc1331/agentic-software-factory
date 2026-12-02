"""Run the source-bound D12 native Windows investigation and acceptance controls."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/v2_p14"))
from ci_artifacts import directory
from ci_capture import MAX_LOG, capture, child_environment
from ci_privacy import JSON_LIMIT, MEMBER_LIMIT, OID, SHA256, bounded_read, is_link, parse
from ci_rust import POWERSHELL_TEST, declared_tests
from package import verify_machine
from p14_d12_results import CASES, MARKER_TESTS, PROBE, acceptance, need, original_powershell, projected_probe, test_result


PRODUCT = "5ce8420e90860d1a781efd51769d0e12394865ed"
REF = "refs/heads/codex/v2-p14-d12-diagnostics"
REPO = "OmegaMc1331/agentic-software-factory"
REPOSITORY_ID = 1331414491
WORKFLOW = ".github/workflows/p14-d12.yml"
TARGET = "x86_64-pc-windows-msvc"
ORIGINAL = POWERSHELL_TEST[2]
PS_SENTINEL = "ASF_R11_POWERSHELL_SYNTHETIC_TOKEN"
DRIVER_SECONDS = 54 * 60
LOCKS = ("Cargo.lock", "apps/dashboard/package-lock.json", "rust-toolchain.toml", ".node-version")
ADDED = (WORKFLOW, "crates/factory-ide/tests/r12_powershell.rs", "crates/factory-ide/tests/support/r12_shell.ps1",
         "scripts/diagnostics/p14_d12.py", "scripts/diagnostics/p14_d12_coverage.test.mjs",
         "scripts/diagnostics/p14_d12_results.py", "scripts/diagnostics/test_p14_d12.py")
CMD = "native_development_terminal_io_resize_reconnect_and_cleanup"
IGNORED = frozenset(("controlled_protocol_cancellation_crash_bounds_and_server_requests", "real_typescript_lsp", "real_python_lsp",
                     "real_rust_lsp", "real_python_dap", "real_javascript_dap", "real_rust_dap", "real_multi_project_language_and_debug_isolation"))


@dataclass(frozen=True)
class Build:
    step: str
    package: str
    name: str
    seconds: int
    baseline: bool = False
    library: bool = False

    def source(self, root):
        return root / "crates" / self.package / ("src/lib.rs" if self.library else f"tests/{self.name}.rs")


@dataclass(frozen=True)
class Case:
    step: str
    build: Build
    selector: str | None = None
    probe: str | None = None
    serial: bool = False
    contention: bool = False


BASELINE = Build("baseline-build", "factory-ide", "services", 960, baseline=True)
PROBES = Build("probe-build", "factory-ide", "r12_powershell", 840)
STREAM = Build("stream-build", "factory-ide", "terminal_stream", 180)
RUNTIME = Build("runtime-build", "factory-runtime", "factory_runtime", 300, library=True)
PROC = Build("supervision-build", "factory-proc", "factory_proc", 180, library=True)
PLAN = (
    BASELINE, Case("historical-baseline", BASELINE, ORIGINAL),
    PROBES, *(Case(name, PROBES, PROBE, probe=name) for name in CASES), Case("marker-parser", PROBES),
    Case("original-services-serial", BASELINE, serial=True), Case("original-services-normal", BASELINE),
    Case("original-fresh", BASELINE, ORIGINAL), Case("original-contention", BASELINE, ORIGINAL, contention=True),
    Case("cmd", BASELINE, CMD), STREAM, Case("cursor-regressions", STREAM),
    RUNTIME, Case("runtime-pty", RUNTIME, "tests::interactive_session_has_a_real_terminal_and_persists_its_mode"),
    Case("runtime-snapshot", RUNTIME, "tests::terminal_snapshot_and_live_output_do_not_overlap"),
    PROC, Case("supervision-cancel", PROC, "tests::cancellation_terminates_the_tree_and_reports_cancelled"),
    Case("supervision-descendants", PROC, "tests::descendants_are_terminated_with_the_tree"),
)


def git(root, *args):
    return subprocess.run(["git", "--no-replace-objects", *args], cwd=root, env=child_environment(os.environ),
                          capture_output=True, check=True, timeout=60).stdout


def clean(root, sha):
    need(git(root, "rev-parse", "HEAD").strip() == sha.encode("ascii") and
         not git(root, "status", "--porcelain=v1", "--untracked-files=normal"))


def verify_event(head, env, event):
    run = env.get("GITHUB_RUN_ID", "")
    need(OID.fullmatch(head) and head != PRODUCT and re.fullmatch(r"[1-9][0-9]{0,14}", run)
         and env.get("GITHUB_REPOSITORY_ID") == str(REPOSITORY_ID) and env.get("GITHUB_EVENT_NAME") == "push"
         and env.get("GITHUB_REF") == REF and env.get("GITHUB_SHA") == head and env.get("GITHUB_JOB") == "windows"
         and env.get("GITHUB_RUN_ATTEMPT") == "1" and env.get("GITHUB_WORKFLOW_REF") == f"{REPO}/{WORKFLOW}@{REF}"
         and event.get("created") is True and event.get("forced") is False and event.get("deleted") is False
         and event.get("after") == head and event.get("ref") == REF and event.get("before") == "0" * 40
         and event.get("repository", {}).get("id") == REPOSITORY_ID)
    return {"productSource": PRODUCT, "diagnosticSource": head, "runId": int(run), "attempt": 1, "target": TARGET}


def checkout(env):
    head = git(ROOT, "rev-parse", "HEAD").decode("ascii").strip()
    clean(ROOT, head)
    need(git(ROOT, "rev-parse", "HEAD^").strip() == PRODUCT.encode("ascii"))
    need(git(ROOT, "diff", "--name-status", "--no-renames", "-z", PRODUCT, head) ==
         b"".join(b"A\0" + name.encode("ascii") + b"\0" for name in ADDED))
    result = verify_event(head, env, parse(bounded_read(Path(env["GITHUB_EVENT_PATH"]), JSON_LIMIT)))
    locks = {name: sha256(git(ROOT, "show", f"{PRODUCT}:{name}")).hexdigest() for name in LOCKS}
    need(all(sha256(git(ROOT, "show", f"{head}:{name}")).hexdigest() == value for name, value in locks.items()))
    return {**result, "inputs": locks}


@contextmanager
def baseline_worktree():
    # Keep the linked checkout on the same volume and under the runner-owned
    # workspace. On Windows a different temp volume may give it a different
    # owner. Git's normal ownership checks remain in effect.
    scratch = ROOT / ".factory"
    scratch.mkdir(exist_ok=True)
    directory(scratch)
    need(scratch.resolve(strict=True) == scratch)
    git(ROOT, "check-ignore", "--quiet", str(scratch))
    with TemporaryDirectory(prefix="d12-baseline-", dir=scratch) as folder:
        parent = Path(folder)
        need(parent.resolve(strict=True) == parent and parent.parent == scratch)
        root = parent / "r11"
        git(ROOT, "-c", "core.hooksPath=NUL", "worktree", "add", "--detach", "--", str(root), PRODUCT)
        try:
            clean(root, PRODUCT)
            yield root
        finally:
            directory(root)
            need(root.resolve(strict=True) == root and root.is_relative_to(parent))
            git(ROOT, "-c", "core.hooksPath=NUL", "worktree", "remove", "--", str(root))


def exe_digest(path, target):
    need(path.parent == target / "debug/deps" and path.resolve(strict=True) == path)
    for location in (target, path.parent.parent, path.parent):
        directory(location)
    # Keep D11's Windows test executable identity contract. Windows may
    # synthesize execute permission for a pathname but omit it for an open
    # descriptor. File type and physical identity are checked separately.
    before = path.lstat()
    need(not is_link(before) and stat.S_ISREG(before.st_mode) and before.st_nlink == 1
         and 64 <= before.st_size <= MEMBER_LIMIT and os.access(path, os.X_OK))
    checksum = sha256()
    with path.open("rb") as stream:
        header = stream.read(min(4096, before.st_size))
        verify_machine(header, TARGET)
        checksum.update(header)
        remaining = before.st_size - len(header)
        while remaining:
            block = stream.read(min(1024 * 1024, remaining))
            need(bool(block))
            checksum.update(block)
            remaining -= len(block)
        after = os.fstat(stream.fileno())
        need(not stream.read(1))
    final = path.lstat()
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_nlink")
    need(not is_link(after) and not is_link(final) and stat.S_ISREG(after.st_mode) and stat.S_ISREG(final.st_mode)
         and all(getattr(before, field) == getattr(after, field) == getattr(final, field) for field in fields))
    return checksum.hexdigest()


def from_cargo(raw, plan, root, target):
    candidates, completed = [], []
    for line in raw.splitlines():
        if not line.startswith(b"{"):
            continue
        row = parse(line)
        what = row.get("reason")
        if what == "build-finished":
            completed.append(row.get("success"))
        if what != "compiler-artifact":
            continue
        description = row["target"]
        if description.get("kind") != ["lib" if plan.library else "test"] or description.get("name") != plan.name:
            continue
        if row.get("profile", {}).get("test") is not True:
            continue
        path = Path(row["executable"])
        need(re.fullmatch(re.escape(plan.name) + r"-[a-f0-9]{16}\.exe", path.name) and
             Path(description["src_path"]).resolve() == plan.source(root).resolve())
        candidates.append(path)
    need(completed == [True] and len(candidates) == 1)
    return candidates[0]


def host_identity():
    import winreg

    need(os.name == "nt" and platform.machine() == "AMD64")
    edition = platform.win32_edition()
    need(edition is not None and re.fullmatch(r"[A-Za-z0-9]{2,40}", edition))
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as key:
        build = winreg.QueryValueEx(key, "CurrentBuildNumber")[0]
        revision = winreg.QueryValueEx(key, "UBR")[0]
    need(re.fullmatch(r"[0-9]{4,6}", build) and type(revision) is int and 0 <= revision <= 65535)
    image = os.environ.get("ImageOS")
    image_version = os.environ.get("ImageVersion")
    need(image is None or re.fullmatch(r"[a-zA-Z0-9-]{1,60}", image))
    need(image_version is None or re.fullmatch(r"[0-9.]{3,30}", image_version))
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    # Windows services may hardlink protected System32 files to the component
    # store. Handle this exact OS executable separately from built artifacts.
    before = shell.lstat()
    need(shell.resolve(strict=True) == shell and not is_link(before) and stat.S_ISREG(before.st_mode)
         and 64 <= before.st_size <= 16 * 1024 * 1024)
    with shell.open("rb") as stream:
        binary = stream.read(before.st_size + 1)
        after = os.fstat(stream.fileno())
    final = shell.lstat()
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_nlink")
    need(len(binary) == before.st_size and not is_link(final) and
         all(getattr(before, field) == getattr(after, field) == getattr(final, field) for field in fields))
    verify_machine(binary, TARGET)
    return {"edition": edition, "build": int(build), "revision": revision, "architecture": "AMD64", "imageOS": image,
            "imageVersion": image_version, "d11ImageVersionMatch": image_version == "20261123.321.1" if image_version else None,
            "nativePowerShellSha256": sha256(binary).hexdigest(), "nativePowerShellMultipleLinks": before.st_nlink > 1}


@contextmanager
def load_cpu(enabled, env):
    if not enabled:
        yield None
        return
    child = subprocess.Popen([sys.executable, "-B", "-c", "import time\nend=time.monotonic()+50\nwhile time.monotonic()<end: pass"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             env=child_environment(env), creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        yield child
    finally:
        if child.poll() is None:
            child.terminate()
        child.wait(timeout=5)


def inventory(case, root):
    if case.selector:
        return {case.selector}
    if case.step == "marker-parser":
        return MARKER_TESTS
    return declared_tests(bounded_read(case.build.source(root), JSON_LIMIT).decode("utf-8"))


def result_for(case, root, raw, code):
    if code not in {0, 101}:
        return "FAIL", "PROCESS_FAILURE", {}
    tests, lines = test_result(raw, inventory(case, root), code)
    if case.probe:
        need(code == 0)
        state, category, detail = projected_probe(lines, case.probe)
        return state, category, {**tests, "probe": detail}
    if ORIGINAL in tests["tests"]:
        proof = original_powershell(lines)
        state, category = acceptance(proof, tests, case.step == "historical-baseline", IGNORED if not case.selector else set())
        return state, category, {**tests, "original": proof}
    ok = code == 0 and all(state == "ok" for state in tests["tests"].values())
    return ("PASS", "CONTROL_PASSED", tests) if ok else ("FAIL", "CONTROL_FAILED", tests)


class Lane:
    def __init__(self, folder, source, baseline):
        self.folder, self.source, self.baseline = folder, source, baseline
        self.target = folder / "target"
        self.deadline = time.monotonic() + DRIVER_SECONDS
        self.binaries = {}
        self.env = {**os.environ, "CARGO_TARGET_DIR": str(self.target), "CARGO_INCREMENTAL": "0", "CARGO_TERM_COLOR": "never",
                    "ASF_P14_PUBLIC_CI": "1", "PYTHONUTF8": "1"}
        for key in (PS_SENTINEL, "ASF_R12_PROBE_CASE", "RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS", "RUST_TEST_THREADS"):
            self.env.pop(key, None)

    def emit(self, kind, **outcome):
        print(json.dumps({"schemaVersion": 1, "kind": kind, **self.source, **outcome}, allow_nan=False, sort_keys=True), flush=True)

    def row(self, step, state, category, code=None, seconds=None, evidence=None):
        row = {"step": step, "state": state, "classification": category, "exit": code, "seconds": seconds, "evidence": evidence or {}}
        self.emit("receipt", **row)
        return row

    def run(self, step, argv, seconds, root, env, project):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            return self.row(step, "BLOCKED", "TIME_BUDGET")
        log = self.folder / (step + ".log")
        captured = capture(argv, log, cwd=root, environment=env, timeout=min(remaining, seconds),
                           progress=lambda elapsed: self.emit("heartbeat", step=step, seconds=round(elapsed, 3)))
        if captured.problem:
            safe = captured.problem if captured.problem in {"TIMEOUT", "OUTPUT_LIMIT", "SCREENING_ERROR", "INTERRUPTED"} else "PROCESS_FAILURE"
            return self.row(step, "FAIL", safe, captured.exit, captured.seconds)
        try:
            state, category, evidence = project(bounded_read(log, MAX_LOG), captured.exit)
        except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
            state, category, evidence = "FAIL", "INCOMPLETE_OR_INVALID_EVIDENCE", {}
        return self.row(step, state, category, captured.exit, captured.seconds, evidence)

    def inputs(self, build):
        return (self.baseline, PRODUCT) if build.baseline else (ROOT, self.source["diagnosticSource"])

    def build(self, plan):
        root, source = self.inputs(plan)
        clean(root, source)
        need(sha256(git(root, "show", f"{source}:Cargo.lock")).hexdigest() == self.source["inputs"]["Cargo.lock"])
        args = ["cargo", "test", "--locked", "-j", "1", "-p", plan.package,
                *(["--lib"] if plan.library else ["--test", plan.name]), "--no-run", "--message-format=json"]
        def proof(raw, code):
            if code:
                return "FAIL", "COMPILATION_FAILURE", {}
            path = from_cargo(raw, plan, root, self.target)
            digest = exe_digest(path, self.target)
            self.binaries[plan] = (path, digest)
            return "PASS", "VERIFIED_BUILD", {"binarySha256": digest, "sourceCommit": source,
                "testSourceSha256": sha256(bounded_read(plan.source(root), JSON_LIMIT)).hexdigest(),
                "profile": "debug", "suite": plan.package + "/" + plan.name}
        return self.run(plan.step, args, plan.seconds, root, self.env, proof)

    def case(self, case):
        if case.build not in self.binaries:
            return self.row(case.step, "BLOCKED", "EXECUTABLE_UNAVAILABLE")
        root, source = self.inputs(case.build)
        clean(root, source)
        path, digest = self.binaries[case.build]
        try:
            need(exe_digest(path, self.target) == digest)
        except (OSError, ValueError):
            return self.row(case.step, "BLOCKED", "INVALID_EXECUTABLE_PROVENANCE")
        args = [str(path), "--show-output", *([case.selector, "--exact"] if case.selector else []),
                *(["--test-threads=1"] if case.serial else []), *(["--ignored"] if case.probe else [])]
        if case.step == "marker-parser":
            args.extend(("--skip", PROBE))
        env = dict(self.env)
        if case.build in (BASELINE, PROBES):
            env[PS_SENTINEL] = "synthetic-r11-fixture-only"
        if case.probe:
            env["ASF_R12_PROBE_CASE"] = case.probe
        with load_cpu(case.contention, env) as worker:
            def proof(raw, code):
                state, category, detail = result_for(case, root, raw, code)
                if worker is not None and worker.poll() is not None:
                    state, category = "FAIL", "CONTENTION_CONTROL_ENDED"
                return state, category, {**detail, "binarySha256": digest, "sourceCommit": source,
                    "threading": "serial" if case.serial else "normal", "contentionWorkers": int(worker is not None)}
            return self.run(case.step, args, 45, root / "crates" / case.build.package, env, proof)


def aggregate(rows, source):
    seen = {}
    keys = {"step", "state", "classification", "exit", "seconds", "evidence"}
    if (any(type(row) is not dict or set(row) != keys or type(row["evidence"]) is not dict for row in rows) or
            [row["step"] for row in rows] != ["native-host", *(plan.step for plan in PLAN)]):
        return {"investigation": "INCOMPLETE", "acceptance": "BLOCKED"}
    accepted = rows[0]["state"] == "PASS" and rows[0]["exit"] == 0
    diagnostic_complete = accepted
    for plan, row in zip(PLAN, rows[1:], strict=True):
        body = row["evidence"]
        if isinstance(plan, Build):
            build_ok = (row["state"] == "PASS" and row["exit"] == 0 and
                        body.get("sourceCommit") == (PRODUCT if plan.baseline else source) and
                        body.get("suite") == plan.package + "/" + plan.name and body.get("profile") == "debug" and
                        all(isinstance(body.get(key), str) and SHA256.fullmatch(body[key]) for key in ("binarySha256", "testSourceSha256")))
            if build_ok:
                seen[plan] = body["binarySha256"]
            accepted &= bool(build_ok)
            diagnostic_complete &= bool(build_ok)
            continue
        tests = body.get("tests", {})
        valid = (plan.build in seen and body.get("binarySha256") == seen[plan.build] and
                 body.get("sourceCommit") == (PRODUCT if plan.build.baseline else source) and type(tests) is dict and
                 bool(tests) and (plan.selector is None or set(tests) == {plan.selector}) and
                 all(state in {"ok", "FAILED", "ignored"} for state in tests.values()))
        if valid and plan.build == BASELINE and plan.selector != CMD:
            try:
                outcome = acceptance(body["original"], body, plan.step == "historical-baseline", IGNORED if not plan.selector else set())
                valid = outcome == (row["state"], row["classification"])
            except (ValueError, KeyError, TypeError):
                valid = False
        if valid and plan.probe:
            probe = body.get("probe", {})
            valid = (tests[PROBE] == "ok" and probe.get("parent_sentinel") is True and
                     probe.get("inputConsumption") in {"OBSERVED", "UNKNOWN", "NOT_RUN"})
            if row["state"] in {"PASS", "CONTROL"}:
                valid = valid and probe.get("inputConsumption") == "OBSERVED" and probe.get("stopped") is True and probe.get("reaped") is True
                if plan.probe.startswith("credential-"):
                    sentinel = "PRESENT" if plan.probe == "credential-positive" else "ABSENT"
                    valid = valid and probe.get("credentialOutcome") == sentinel and probe.get("credentialCheck") == "EXECUTED"
        diagnostic_complete &= bool(valid)
        control = plan.step == "historical-baseline" or plan.probe in {"credential-positive", "file-missing", "file-unexpected"}
        eligible = row["state"] == "PASS" and row["exit"] == 0 or control and row["state"] == "CONTROL" and (
            (row["classification"], row["exit"]) == ("REPRODUCED_MARKER_TIMEOUT", 101) and plan.step == "historical-baseline" or
            (row["classification"], row["exit"]) == ("EXPECTED_CONTROL", 0) and plan.step != "historical-baseline")
        accepted &= bool(valid and eligible)
    return {"investigation": "COMPLETE" if diagnostic_complete else "INCOMPLETE", "acceptance": "PASS" if accepted else "FAIL"}


def execute(lane):
    def host(_raw, code):
        return ("PASS", "NATIVE_HOST_VERIFIED", host_identity()) if code == 0 else ("FAIL", "HOST_FAILURE", {})
    rows = [lane.run("native-host", [sys.executable, "-B", "scripts/v2_p14/package.py", "host", "--target", TARGET],
                     120, ROOT, lane.env, host)]
    if rows[0]["state"] == "PASS":
        for plan in PLAN:
            rows.append(lane.build(plan) if isinstance(plan, Build) else lane.case(plan))
    result = aggregate(rows, lane.source["diagnosticSource"])
    lane.emit("aggregate", **result, required=len(PLAN) + 1, receipts=len(rows), scope="DIAGNOSTIC_ONLY")
    return 0 if result["acceptance"] == "PASS" else 1


def main():
    source = checkout(os.environ)
    with TemporaryDirectory(prefix="asf-d12-private-", dir=os.environ["RUNNER_TEMP"]) as path:
        folder = Path(path).resolve(strict=True)
        with baseline_worktree() as baseline:
            return execute(Lane(folder, source, baseline))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, TypeError, AttributeError, KeyError, subprocess.SubprocessError):
        print('{"schemaVersion":1,"kind":"error","classification":"PROVENANCE_OR_CONTRACT_FAILURE"}')
        sys.exit(1)
