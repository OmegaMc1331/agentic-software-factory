"""Run the bounded, source-bound D13 Windows terminal comparison."""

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
import threading
import time
import tomllib

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/v2_p14"))
from ci_capture import WindowsJob, child_environment
from ci_privacy import JSON_LIMIT, OID, is_link, parse, bounded_read
from package import verify_machine
from p14_d13_results import CASES, CMD, COMPARE, ORIGINAL, RECONSTRUCT, differential, need, original, original_state, project, verified_observation

PRODUCT = "5ce8420e90860d1a781efd51769d0e12394865ed"
REPO = "OmegaMc1331/agentic-software-factory"
REPO_ID = 1331414491
BRANCH = "codex/v2-p14-d13-diagnostics"
REF = "refs/heads/" + BRANCH
WORKFLOW = ".github/workflows/p14-d13.yml"
TARGET = "x86_64-pc-windows-msvc"
DRIVER_SECONDS = 27 * 60
SENTINEL = "ASF_R11_POWERSHELL_SYNTHETIC_TOKEN"
LOCKS = ("Cargo.lock", "apps/dashboard/package-lock.json", "rust-toolchain.toml", ".node-version")
PTY_CHECKSUM = "b4a596a2b3d2752d94f51fac2d4a96737b8705dddd311a32b9af47211f08671e"
ADDED = {
    WORKFLOW, "crates/factory-ide/tests/r13_powershell.rs",
    "crates/factory-ide/tests/support/r13_d12_bootstrap.ps1", "crates/factory-ide/tests/support/r13_startup.ps1",
    "crates/factory-runtime/tests/r13_conpty.rs", "crates/factory-runtime/tests/support/r13_terminal.rs",
    "scripts/diagnostics/p14_d13.py", "scripts/diagnostics/p14_d13_results.py",
    "scripts/diagnostics/p14_d13_coverage.test.mjs", "scripts/diagnostics/test_p14_d13.py",
}


@dataclass(frozen=True)
class Build:
    step: str
    package: str
    test: str
    seconds: int

    def file(self, root):
        return root / "crates" / self.package / "tests" / (self.test + ".rs")


BASELINE = Build("baseline-build", "factory-ide", "services", 720)
ASF = Build("asf-build", "factory-ide", "r13_powershell", 240)
REFERENCE = Build("reference-build", "factory-runtime", "r13_conpty", 180)
BUILDS = (BASELINE, ASF, REFERENCE)
CASES_UNCONDITIONAL = tuple(name for name in CASES if name not in RECONSTRUCT)
EXPECTED = ("native-host", *(build.step for build in BUILDS), "marker-parser", *CASES_UNCONDITIONAL, *RECONSTRUCT,
            "original-acceptance", "native-cmd")


def git(root, *args):
    return subprocess.check_output(["git", "--no-replace-objects", *args], cwd=root,
                                   stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=20)


def clean(root, sha):
    need(git(root, "rev-parse", "HEAD").strip() == sha.encode() and not git(root, "status", "--porcelain"))


def verify_event(head, env, event):
    run = env.get("GITHUB_RUN_ID", "")
    need(OID.fullmatch(head) and head != PRODUCT and re.fullmatch(r"[1-9][0-9]{0,14}", run) and
         env.get("GITHUB_REPOSITORY_ID") == str(REPO_ID) and env.get("GITHUB_REF") == REF and
         env.get("GITHUB_SHA") == head and env.get("GITHUB_EVENT_NAME") == "push" and
         env.get("GITHUB_JOB") == "windows" and env.get("GITHUB_RUN_ATTEMPT") == "1" and
         env.get("GITHUB_WORKFLOW_REF") == f"{REPO}/{WORKFLOW}@{REF}" and
         event.get("ref") == REF and event.get("after") == head and event.get("before") == "0" * 40 and
         event.get("created") is True and event.get("forced") is False and event.get("deleted") is False and
         event.get("repository", {}).get("id") == REPO_ID)
    return {"productSource": PRODUCT, "diagnosticSource": head, "runId": int(run), "attempt": 1, "target": TARGET}


def exact_inputs(head):
    clean(ROOT, head)
    need(git(ROOT, "rev-parse", "HEAD^").strip().decode() == PRODUCT)
    changes = git(ROOT, "diff", "--name-status", "--no-renames", "-z", PRODUCT, head)
    need(changes == b"".join(b"A\0" + path.encode() + b"\0" for path in sorted(ADDED)))
    raw = {name: git(ROOT, "show", f"{PRODUCT}:{name}") for name in LOCKS}
    need(all(git(ROOT, "show", f"{head}:{name}") == data for name, data in raw.items()))
    packages = tomllib.loads(raw["Cargo.lock"].decode())["package"]
    locked = [pkg for pkg in packages if pkg["name"] == "portable-pty"]
    need(len(locked) == 1 and locked[0]["version"] == "0.9.0" and locked[0]["checksum"] == PTY_CHECKSUM and
         locked[0]["source"] == "registry+https://github.com/rust-lang/crates.io-index")
    return {name: sha256(data).hexdigest() for name, data in raw.items()}


def recipe_keys(root):
    # Bind the reference key set to the exact production function. Fixed
    # insertion of PYTHONUNBUFFERED is mirrored in the Rust Launch type.
    code = git(root, "show", f"{PRODUCT}:crates/factory-ide/src/config.rs").decode()
    signature = "pub fn environment() -> BTreeMap<String, String> {"
    need(code.count(signature) == 1)
    body = code.split(signature, 1)[1]
    block = re.match(r'\s*let mut values: BTreeMap<_, _> = \[\s*((?:"[A-Za-z0-9_()]+",\s*)+)\]', body)
    need(block is not None and 'values.insert("PYTHONUNBUFFERED".into(), "1".into());' in body and
         '.filter_map(|key| std::env::var(key).ok().map(|value| (key.into(), value)))' in body)
    keys = re.findall(r'"([A-Za-z0-9_()]+)"', block[1])
    need(10 <= len(keys) <= 40 and len({key.upper() for key in keys}) == len(keys) and
         all(not re.search(r"TOKEN|PASSWORD|SECRET|API.?KEY", key, re.I) for key in keys))
    return keys


@contextmanager
def baseline_worktree():
    scratch = ROOT / ".factory"
    scratch.mkdir(exist_ok=True)
    need(scratch.resolve(strict=True) == scratch and not is_link(scratch.lstat()))
    git(ROOT, "check-ignore", "--quiet", str(scratch))
    with TemporaryDirectory(prefix="d13-baseline-", dir=scratch) as area:
        parent = Path(area)
        need(parent.resolve(strict=True) == parent and parent.parent == scratch)
        root = parent / "r11"
        git(ROOT, "-c", "core.hooksPath=NUL", "worktree", "add", "--detach", "--", str(root), PRODUCT)
        try:
            clean(root, PRODUCT)
            yield root
        finally:
            need(root.resolve(strict=True) == root and root.is_relative_to(parent) and not is_link(root.lstat()))
            git(ROOT, "-c", "core.hooksPath=NUL", "worktree", "remove", "--", str(root))


def executable_digest(path, cap, single=True):
    need(not is_link(path.lstat()) and path.resolve(strict=True) == path)
    before = path.lstat()
    need(stat.S_ISREG(before.st_mode) and 64 <= before.st_size <= cap and (not single or before.st_nlink == 1))
    with path.open("rb") as stream:
        header = stream.read(min(65536, before.st_size))
        verify_machine(header, TARGET)
        stream.seek(0)
        digest, seen = sha256(), 0
        while chunk := stream.read(1024 * 1024):
            seen += len(chunk)
            need(seen <= before.st_size)
            digest.update(chunk)
        during = os.fstat(stream.fileno())
    after = path.lstat()
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_nlink")
    need(seen == before.st_size and not is_link(after) and
         all(getattr(before, field) == getattr(during, field) == getattr(after, field) for field in fields))
    return digest.hexdigest()


def actual_host(root):
    import winreg

    need(os.name == "nt" and platform.machine() == "AMD64")
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as key:
        build = winreg.QueryValueEx(key, "CurrentBuildNumber")[0]
        revision = winreg.QueryValueEx(key, "UBR")[0]
    edition, image, version = platform.win32_edition(), os.environ.get("ImageOS"), os.environ.get("ImageVersion")
    need(re.fullmatch(r"[0-9]{4,6}", build) and 0 <= revision <= 65535 and re.fullmatch(r"[A-Za-z0-9]{2,40}", edition) and
         (image is None or re.fullmatch(r"[A-Za-z0-9-]{1,60}", image)) and
         (version is None or re.fullmatch(r"[0-9.]{3,30}", version)))
    pinned = tomllib.loads(git(root, "show", f"{PRODUCT}:rust-toolchain.toml").decode())["toolchain"]["channel"]
    rust = subprocess.check_output(["rustc", "--version"], cwd=root, stdin=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE, timeout=20).decode("ascii").strip()
    need(re.fullmatch(r"rustc " + re.escape(pinned) + r" \([a-f0-9]{9} [0-9]{4}-[0-9]{2}-[0-9]{2}\)", rust))
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    return {"edition": edition, "build": int(build), "revision": revision, "architecture": "AMD64",
            "imageOS": image, "imageVersion": version, "d12ImageVersionMatch": version == "20261123.321.1" if version else None,
            "nativePowerShellSha256": executable_digest(shell, 16 * 1024 * 1024, single=False),
            "portablePty": "0.9.0", "portablePtyChecksum": PTY_CHECKSUM, "rustc": rust}


def capture(argv, *, root, env, ceiling, limit, progress, resource=lambda: True):
    """Keep transient process bytes in RAM and close the process tree on all exits."""
    data = bytearray()
    overflow, read_fault = threading.Event(), threading.Event()
    began = time.monotonic()
    code, problem = None, None
    owner = WindowsJob()
    try:
        process = subprocess.Popen(argv, cwd=root, env=child_environment(env), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except BaseException:
        owner.close()
        raise
    with process as proc:
        def drain():
            try:
                while chunk := proc.stdout.read1(8192):
                    if len(data) + len(chunk) > limit:
                        overflow.set()
                    if not overflow.is_set():
                        data.extend(chunk)
            except OSError:
                read_fault.set()
        try:
            owner.attach(proc)
            reader = threading.Thread(target=drain, daemon=True)
            reader.start()
            next_beat = 30
            while proc.poll() is None:
                elapsed = time.monotonic() - began
                if overflow.is_set() or elapsed >= ceiling or not resource():
                    problem = "OUTPUT_LIMIT" if overflow.is_set() else "TIMEOUT" if elapsed >= ceiling else "RESOURCE_LIMIT"
                    break
                if elapsed >= next_beat:
                    progress(elapsed)
                    next_beat += 30
                try:
                    proc.wait(timeout=0.25)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            owner.close()
            if proc.poll() is None:
                proc.kill()
            code = proc.wait(timeout=5)
        reader.join(timeout=3)
        need(not reader.is_alive())
        if overflow.is_set():
            problem = "OUTPUT_LIMIT"
        elif read_fault.is_set() and not problem:
            problem = "OUTPUT_READ"
    return code, round(time.monotonic() - began, 3), bytes(data), problem


def cargo_executable(raw, build, root, target):
    matches, finished = [], []
    for line in raw.splitlines():
        if line.startswith(b"{"):
            record = parse(line)
            if record["reason"] == "build-finished":
                finished.append(record["success"])
            if record["reason"] == "compiler-artifact" and record["target"]["name"] == build.test and record["target"]["kind"] == ["test"]:
                need(record["profile"]["test"] is True and Path(record["target"]["src_path"]).resolve() == build.file(root).resolve())
                matches.append(Path(record["executable"]))
    need(finished == [True] and len(matches) == 1)
    path = matches[0]
    need(path.parent == target / "debug/deps" and re.fullmatch(re.escape(build.test) + r"-[a-f0-9]{16}\.exe", path.name))
    return path


class Lane:
    def __init__(self, source, baseline, folder, *, target=None, offline=False, resource=lambda: True, emit=print):
        self.source, self.baseline, self.folder = source, baseline, folder
        self.target = target or folder / "target"
        self.offline, self.resource, self.emit = offline, resource, emit
        self.deadline = time.monotonic() + DRIVER_SECONDS
        self.binaries = {}
        self.keys = recipe_keys(baseline)
        self.parent = {key: os.environ[key] for key in self.keys if key in os.environ}
        self.parent.update(TMP=str(folder), TEMP=str(folder))
        self.count = len(self.parent) + 1
        self.env = {**os.environ, "CARGO_TARGET_DIR": str(self.target), "CARGO_INCREMENTAL": "0", "CARGO_TERM_COLOR": "never",
                    "CARGO_PROFILE_DEV_DEBUG": "0", "CARGO_PROFILE_TEST_DEBUG": "0"}
        for key in ("RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS", "RUST_TEST_THREADS"):
            self.env.pop(key, None)

    def record(self, kind, **value):
        self.emit(json.dumps({"schemaVersion": 1, "kind": kind, **self.source, **value}, sort_keys=True, allow_nan=False))

    def row(self, step, state, category, code=None, seconds=None, evidence=None):
        row = {"step": step, "state": state, "classification": category, "exit": code, "seconds": seconds, "evidence": evidence or {}}
        self.record("receipt", **row)
        return row

    def run(self, step, command, root, env, ceiling, project_output, limit=1024 * 1024):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            return self.row(step, "BLOCKED", "DRIVER_BUDGET")
        try:
            code, seconds, raw, problem = capture(command, root=root, env=env, ceiling=min(ceiling, remaining), limit=limit,
                                progress=lambda elapsed: self.record("heartbeat", step=step, seconds=round(elapsed, 3)), resource=self.resource)
        except (OSError, ValueError, subprocess.SubprocessError):
            return self.row(step, "FAIL", "CAPTURE_FAILURE")
        if problem:
            return self.row(step, "FAIL", problem, code, seconds)
        try:
            state, category, evidence = project_output(raw, code)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            state, category, evidence = "FAIL", "INVALID_EVIDENCE", {}
        return self.row(step, state, category, code, seconds, evidence)

    def build(self, build):
        root, source = (self.baseline, PRODUCT) if build == BASELINE else (ROOT, self.source["diagnosticSource"])
        clean(root, source)
        need(sha256(git(root, "show", f"{source}:Cargo.lock")).hexdigest() == self.source["inputs"]["Cargo.lock"])
        command = ["cargo", "test", "--locked", *(["--offline"] if self.offline else []), "-j", "1",
                   "-p", build.package, "--test", build.test, "--no-run", "--message-format=json"]
        def proof(raw, code):
            if code:
                return "FAIL", "COMPILATION_FAILURE", {}
            path = cargo_executable(raw, build, root, self.target)
            digest = executable_digest(path, 256 * 1024 * 1024)
            self.binaries[build] = (path, digest, source)
            return "PASS", "VERIFIED_BUILD", {"binarySha256": digest, "sourceCommit": source,
                "testSourceSha256": sha256(bounded_read(build.file(root), JSON_LIMIT)).hexdigest(),
                "suite": build.package + "/" + build.test, "profile": "debug"}
        return self.run(build.step, command, root, self.env, build.seconds, proof, limit=16 * 1024 * 1024)

    def case(self, name):
        build = BASELINE if name in {"original-acceptance", "native-cmd"} else REFERENCE if name in COMPARE[1:] else ASF
        if build not in self.binaries:
            return self.row(name, "BLOCKED", "EXECUTABLE_UNAVAILABLE")
        path, digest, source = self.binaries[build]
        try:
            need(executable_digest(path, 256 * 1024 * 1024) == digest)
        except (OSError, ValueError):
            return self.row(name, "BLOCKED", "INVALID_EXECUTABLE_PROVENANCE")
        environment = {**self.parent, SENTINEL: "synthetic-r11-fixture-only", "ASF_P14_PUBLIC_CI": "1"}
        args = [str(path), "--show-output", "--test-threads=1"]
        if name == "marker-parser":
            args.extend(["--skip", "r13_asf_observation"])
            selector = None
        elif build == BASELINE:
            selector = ORIGINAL if name == "original-acceptance" else CMD
            args.extend([selector, "--exact"])
        else:
            selector = "r13_reference_observation" if build == REFERENCE else "r13_asf_observation"
            args.extend([selector, "--exact", "--ignored"])
            area = self.folder / ("comparison" if name in COMPARE else name)
            project_dir = area / "project"
            project_dir.mkdir(parents=True, exist_ok=name in COMPARE)
            need(project_dir.resolve(strict=True) == project_dir and not is_link(area.lstat()) and not is_link(project_dir.lstat()))
            environment.update(ASF_R13_FIXTURE=str(area), ASF_R13_CASE=name, ASF_R13_FILTERED_KEYS=",".join(self.keys))
        def proof(raw, code):
            if selector is None:
                names = {"r13_startup_projection_rejects_unrestricted_values", "support::r13_shared_marker_contract"}
                executed = re.findall(rb"(?m)^test ([a-z0-9_:]+) \.\.\. ok\r?$", raw)
                need(code == 0 and {value.decode() for value in executed} == names and len(executed) == 2 and
                     re.search(rb"(?m)^test result: ok\. 2 passed; 0 failed; 0 ignored;", raw))
                state, body = "PASS", {"tests": sorted(names)}
            elif build == BASELINE:
                state, body = original(raw, selector, code)
            else:
                state, body = project(raw, name, selector, code, self.count)
            return state, "OBSERVED", {**body, "sourceCommit": source, "binarySha256": digest}
        return self.run(name, args, self.folder, environment, 30 if build == BASELINE else 28, proof)


def summarize(rows, source):
    if [row["step"] for row in rows] != list(EXPECTED):
        return {"investigation": "INCOMPLETE", "acceptance": "BLOCKED", "comparison": {"configuration": "INCOMPLETE", "case": "G"}}
    steps = {row["step"]: row for row in rows}
    builds = {}
    for build in BUILDS:
        row = steps[build.step]
        proof = row["evidence"]
        if (row["state"] == "PASS" and row["exit"] == 0 and proof.get("sourceCommit") == (PRODUCT if build == BASELINE else source) and
                proof.get("suite") == build.package + "/" + build.test and proof.get("profile") == "debug" and
                all(re.fullmatch(r"[a-f0-9]{64}", proof.get(key, "")) for key in ("testSourceSha256", "binarySha256"))):
            builds[build] = proof
    env_count = steps["native-host"]["evidence"]["filteredKeyCount"]
    proven = {}
    for name in EXPECTED[4:]:
        row = steps[name]
        build = BASELINE if name in {"original-acceptance", "native-cmd"} else REFERENCE if name in COMPARE[1:] else ASF
        fields = row["evidence"]
        if (fields and build in builds and fields.get("sourceCommit") == builds[build]["sourceCommit"] and
                fields.get("binarySha256") == builds[build]["binarySha256"]):
            if name in CASES:
                body = {key: value for key, value in fields.items() if key not in {"sourceCommit", "binarySha256"}}
                try:
                    state, _ = verified_observation(body, name, env_count)
                except (ValueError, KeyError, TypeError):
                    continue
                if state != row["state"] or row["exit"] != 0:
                    continue
            elif name == "original-acceptance":
                body = {key: value for key, value in fields.items() if key not in {"sourceCommit", "binarySha256"}}
                try:
                    if original_state(body, row["exit"]) != row["state"]:
                        continue
                except (ValueError, KeyError, TypeError):
                    continue
            proven[name] = fields
    compare = differential(proven)
    leak = any(proven.get(name, {}).get("credential") == "PRESENT" for name in ("startup", "asf-credential"))
    if leak:
        compare["case"] = "F"
    elif "startup" not in proven or steps["startup"]["state"] != "PASS":
        compare["case"] = "E"
    investigation = (len(builds) == 3 and steps["native-host"]["state"] == "PASS" and
                     all(name in proven and steps[name]["state"] == "PASS" for name in ("marker-parser", "startup", "startup-positive", "native-cmd")) and
                     compare["configuration"] == "MATCH" and compare["case"] in {"A", "B", "C", "D"} and
                     all(name in proven for name in (*CASES_UNCONDITIONAL, "original-acceptance")) and
                     all(name in proven or (steps[name]["state"] == "DEFERRED" and steps["asf-inline"]["state"] == "UNRESOLVED")
                         for name in RECONSTRUCT))
    acceptance = (not leak and investigation and steps["original-acceptance"]["state"] == "PASS" and
                  all(steps[name]["state"] == "PASS" for name in ("asf-inline", "asf-credential", *RECONSTRUCT)))
    return {"investigation": "COMPLETE" if investigation else "INCOMPLETE",
            "acceptance": "PASS" if acceptance else "FAIL", "comparison": compare}


def execute(lane):
    began = time.monotonic()
    host = {**actual_host(lane.baseline), "filteredKeyCount": lane.count}
    rows = [lane.row("native-host", "PASS", "HOST_VERIFIED", 0, round(time.monotonic() - began, 3), host)]
    rows.extend(lane.build(build) for build in BUILDS)
    rows.append(lane.case("marker-parser"))
    rows.extend(lane.case(name) for name in CASES_UNCONDITIONAL)
    minimal = next(row for row in rows if row["step"] == "asf-inline")
    for name in RECONSTRUCT:
        if minimal["state"] == "PASS":
            rows.append(lane.case(name))
        elif minimal["state"] == "UNRESOLVED":
            rows.append(lane.row(name, "DEFERRED", "MINIMAL_RESULT_UNAVAILABLE"))
        else:
            rows.append(lane.row(name, "BLOCKED", "MINIMAL_PREREQUISITE_FAILED"))
    rows.extend(lane.case(name) for name in ("original-acceptance", "native-cmd"))
    result = summarize(rows, lane.source["diagnosticSource"])
    lane.record("aggregate", **result, required=len(EXPECTED), receipts=len(rows), scope="DIAGNOSTIC_ONLY")
    return 0 if result["investigation"] == "COMPLETE" and result["acceptance"] == "PASS" else 1


def main():
    head = git(ROOT, "rev-parse", "HEAD").decode("ascii").strip()
    event = parse(bounded_read(Path(os.environ["GITHUB_EVENT_PATH"]), JSON_LIMIT))
    source = {**verify_event(head, os.environ, event), "inputs": exact_inputs(head)}
    with TemporaryDirectory(prefix="asf-d13-private-", dir=os.environ["RUNNER_TEMP"]) as folder, baseline_worktree() as baseline:
        return execute(Lane(source, baseline, Path(folder).resolve(strict=True), emit=lambda line: print(line, flush=True)))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        print('{"schemaVersion":1,"kind":"error","classification":"PROVENANCE_OR_CONTRACT_FAILURE"}')
        sys.exit(1)
