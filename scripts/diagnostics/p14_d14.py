"""Run the bounded, source-bound D14 Windows cmdlet and provider comparison."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import ctypes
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
from ci_privacy import JSON_LIMIT, OID, is_link, parse, bounded_read, screen
from package import verify_machine
from p14_d14_cases import BASE, ENV_FIELDS, FIELDS, MODULES, OPTIONAL, PROOF, SENTINEL, optional_probes, script
from p14_d14_results import ORIGINAL, SELECTOR, asf_session, console_marks, need, observation, original

PRODUCT = "5ce8420e90860d1a781efd51769d0e12394865ed"
REPO = "OmegaMc1331/agentic-software-factory"
REPO_ID = 1331414491
BRANCH = "codex/v2-p14-d14-diagnostics"
REF = "refs/heads/" + BRANCH
WORKFLOW = ".github/workflows/p14-d14.yml"
TARGET = "x86_64-pc-windows-msvc"
DRIVER_SECONDS = 27 * 60
LOCKS = ("Cargo.lock", "apps/dashboard/package-lock.json", "rust-toolchain.toml", ".node-version")
PTY_CHECKSUM = "b4a596a2b3d2752d94f51fac2d4a96737b8705dddd311a32b9af47211f08671e"
ADDED = {
    WORKFLOW, "crates/factory-ide/tests/r14_powershell.rs",
    "scripts/diagnostics/p14_d14.py", "scripts/diagnostics/p14_d14_cases.py",
    "scripts/diagnostics/p14_d14_results.py", "scripts/diagnostics/r14_environment.ps1",
    "scripts/diagnostics/p14_d14_coverage.test.mjs", "scripts/diagnostics/test_p14_d14.py",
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
ASF = Build("probe-build", "factory-ide", "r14_powershell", 300)
BUILDS = (BASELINE, ASF)
EXPECTED = ("native-host", *(build.step for build in BUILDS), "marker-parser",
            *(probe.name for probe in BASE), *OPTIONAL, "original-acceptance")
PROBE_SECONDS = 18
ORIGINAL_SECONDS = 30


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
    with TemporaryDirectory(prefix="d14-baseline-", dir=scratch) as area:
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
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)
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

def native_file(path):
    need(path.resolve(strict=True) == path and not any(is_link(item.lstat()) for item in (path, *path.parents)))


def shell_manifest(path, module):
    native_file(path)
    need(path.is_file() and 0 < path.stat().st_size <= 256 * 1024)
    with path.open("rb") as stream:
        raw = stream.read(256 * 1024 + 1)
    need(len(raw) <= 256 * 1024)
    data = raw.decode("utf-16").encode("utf-8") if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else raw
    match = re.findall(rb"(?mi)^\s*GUID\s*=\s*['\"]([a-f0-9-]{36})['\"]", data)
    need([value.decode("ascii").lower() for value in match] == [MODULES[module]])
    return sha256(raw).hexdigest()


def trusted_installation(parent):
    from winreg import HKEY_LOCAL_MACHINE, OpenKey, QueryValueEx

    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.WinDLL("kernel32").GetWindowsDirectoryW(buffer, len(buffer))
    need(0 < length < len(buffer) and Path(parent["SystemRoot"]) == Path(buffer.value))
    shell = Path(buffer.value) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    native_file(shell)
    root = shell.parent / "Modules"
    native_file(root)
    with OpenKey(HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion") as key:
        program_files = Path(QueryValueEx(key, "ProgramFilesDir")[0])
    native_file(program_files)
    machine = program_files / "WindowsPowerShell/Modules"
    if machine.exists():
        native_file(machine)
    paths = {name: root / name / (name + ".psd1") for name in MODULES}
    manifests = {name: shell_manifest(path, name) for name, path in paths.items()}
    return {"shell": shell, "root": root, "machine": machine, "manifests": paths, "digests": manifests}


def verify_file(project):
    path = project / "r14-proof.txt"
    try:
        native_file(path)
        return "EXACT" if bounded_read(path, 64) == PROOF else "UNEXPECTED"
    except FileNotFoundError:
        return "MISSING"
    except (OSError, ValueError):
        return "UNREADABLE"


def bounded_cache(path):
    try:
        native_file(path)
        info = path.lstat()
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= 16 * 1024 * 1024
    except (OSError, ValueError):
        return False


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
        self.installation = trusted_installation(self.parent)
        self.host = actual_host(baseline)
        self.env = {**os.environ, "CARGO_TARGET_DIR": str(self.target), "CARGO_INCREMENTAL": "0", "CARGO_TERM_COLOR": "never",
                    "CARGO_PROFILE_DEV_DEBUG": "0", "CARGO_PROFILE_TEST_DEBUG": "0"}
        for key in ("RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS", "RUST_TEST_THREADS"):
            self.env.pop(key, None)

    def record(self, kind, **value):
        line = json.dumps({"schemaVersion": 1, "kind": kind, **self.source, **value}, sort_keys=True, allow_nan=False)
        screen(line.encode("ascii"))
        self.emit(line)

    def row(self, step, state, category, code=None, seconds=None, evidence=None):
        row = {"step": step, "state": state, "classification": category, "exit": code, "seconds": seconds, "evidence": evidence or {}}
        self.record("receipt", **row)
        return row

    def run(self, step, command, root, env, ceiling, project_output, *, limit=128 * 1024, retain_timeout=False):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            return self.row(step, "BLOCKED", "DRIVER_BUDGET")
        try:
            code, seconds, raw, problem = capture(
                command, root=root, env=env, ceiling=min(ceiling, remaining), limit=limit,
                progress=lambda elapsed: self.record("heartbeat", step=step, seconds=round(elapsed, 3)), resource=self.resource,
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            return self.row(step, "FAIL", "CAPTURE_OR_CONTAINMENT_FAILURE")
        if problem and (problem != "TIMEOUT" or not retain_timeout):
            return self.row(step, "FAIL", problem, code, seconds)
        try:
            state, category, evidence = project_output(raw, code, problem)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            state, category, evidence = "FAIL", "INVALID_EVIDENCE", {}
        return self.row(step, state, category, code, seconds, evidence)

    def build(self, build):
        root, source = (self.baseline, PRODUCT) if build == BASELINE else (ROOT, self.source["diagnosticSource"])
        clean(root, source)
        need(sha256(git(root, "show", f"{source}:Cargo.lock")).hexdigest() == self.source["inputs"]["Cargo.lock"])
        command = ["cargo", "test", "--locked", *(["--offline"] if self.offline else []), "-j", "1",
                   "-p", build.package, "--test", build.test, "--no-run", "--message-format=json"]

        def proof(raw, code, _problem):
            if code:
                return "FAIL", "COMPILATION_FAILURE", {}
            path = cargo_executable(raw, build, root, self.target)
            digest = executable_digest(path, 256 * 1024 * 1024)
            self.binaries[build] = (path, digest, source)
            return "PASS", "VERIFIED_BUILD", {"binarySha256": digest, "sourceCommit": source,
                "testSourceSha256": sha256(bounded_read(build.file(root), JSON_LIMIT)).hexdigest(),
                "suite": build.package + "/" + build.test, "profile": "debug"}
        return self.run(build.step, command, root, self.env, build.seconds, proof, limit=16 * 1024 * 1024)

    def fixture(self, name):
        need(re.fullmatch(r"[a-z0-9-]{1,48}", name))
        area = self.folder / name
        project, cache = area / "project", area / "localapp"
        project.mkdir(parents=True)
        cache.mkdir()
        for item in (area, project, cache):
            need(item.resolve(strict=True) == item and item.is_relative_to(self.folder) and not is_link(item.lstat()))
        env = {**self.parent, "LOCALAPPDATA": str(cache), SENTINEL: "asf-r14-owned-fixture",
               "ASF_P14_PUBLIC_CI": "1"}
        return area, project, cache, env

    def binary(self, build):
        if build not in self.binaries:
            return None
        path, digest, source = self.binaries[build]
        try:
            need(executable_digest(path, 256 * 1024 * 1024) == digest)
        except (OSError, ValueError):
            return None
        return path, {"binarySha256": digest, "sourceCommit": source, "suite": build.package + "/" + build.test}

    def baseline_case(self, name):
        build = BASELINE if name == "original-acceptance" else ASF
        if build == BASELINE and not self.shell_again():
            return self.row(name, "BLOCKED", "NATIVE_SHELL_PROVENANCE")
        executable = self.binary(build)
        if executable is None:
            return self.row(name, "BLOCKED", "BUILD_OR_EXECUTABLE_PROVENANCE")
        path, provenance = executable

        def proof(raw, code, _problem):
            if build == BASELINE:
                state, category, evidence = original(raw, code)
            else:
                test = b"r14_marker_projection_preserves_boundaries"
                need(code == 0 and b"test " + test + b" ... ok" in raw.splitlines() and
                     re.search(rb"(?m)^test result: ok\. 1 passed; 0 failed; 0 ignored;", raw))
                state, category, evidence = "PASS", "VERIFIED_PARSER_TEST", {"test": test.decode()}
            return state, category, {**evidence, **provenance}
        _, project, _, env = self.fixture(name)
        selector = ORIGINAL if build == BASELINE else "r14_marker_projection_preserves_boundaries"
        return self.run(name, [str(path), selector, "--exact", "--show-output", "--test-threads=1"], project, env,
                        ORIGINAL_SECONDS if build == BASELINE else 15, proof)

    def probe(self, probe):
        if probe.mode == "ordinary":
            return self.ordinary(probe)
        executable = self.binary(ASF)
        if executable is None:
            return self.row(probe.name, "BLOCKED", "BUILD_OR_EXECUTABLE_PROVENANCE")
        if probe.variant == "trusted" and not self.trusted_again():
            return self.row(probe.name, "BLOCKED", "TRUSTED_MODULE_PROVENANCE")
        if not self.shell_again():
            return self.row(probe.name, "BLOCKED", "NATIVE_SHELL_PROVENANCE")
        path, provenance = executable
        area, project, _, env = self.fixture(probe.name)
        env.update(ASF_R14_FIXTURE=str(area), ASF_R14_MODE=probe.mode, ASF_R14_PROBE=script(probe, self.installation))
        if probe.file_proof == "read":
            (project / "r14-proof.txt").write_bytes(PROOF)

        def proof(raw, code, problem):
            marks, session = asf_session(raw, code, probe)
            state, category, evidence = observation(probe, marks, session, verify_file(project) if probe.file_proof else "NOT_RUN",
                                                    code, problem)
            return state, category, {**evidence, **provenance, **self.shell_provenance()}
        return self.run(probe.name, [str(path), SELECTOR, "--exact", "--ignored", "--show-output", "--test-threads=1"],
                        project, env, PROBE_SECONDS, proof)

    def shell_again(self):
        try:
            path = self.installation["shell"]
            native_file(path)
            return executable_digest(path, 16 * 1024 * 1024, single=False) == self.host["nativePowerShellSha256"]
        except (OSError, ValueError):
            return False

    def trusted_again(self):
        try:
            return all(shell_manifest(path, name) == self.installation["digests"][name]
                       for name, path in self.installation["manifests"].items())
        except (OSError, ValueError):
            return False

    def shell_provenance(self):
        return {"nativePowerShellSha256": self.host["nativePowerShellSha256"], "recipe": "FILTERED_NOPROFILE_DISPOSABLE_TEMP_AND_CACHE"}

    def ordinary(self, probe):
        if not self.shell_again():
            return self.row(probe.name, "BLOCKED", "NATIVE_SHELL_PROVENANCE")
        _, project, cache, parent = self.fixture(probe.name)
        # Exact set from the frozen public IDE recipe. -NonInteractive and pipe
        # stdio are intentionally different from the interactive terminal.
        env = {key: parent[key] for key in self.keys if key in parent}
        need(SENTINEL in parent and SENTINEL not in env and not {"PSModulePath", "PSModuleAnalysisCachePath"} & env.keys())
        env["PYTHONUNBUFFERED"] = "1"
        argv = [str(self.installation["shell"]), "-NoLogo", "-NoProfile", "-NonInteractive"]
        if probe.operation == "environment":
            audit = ROOT / "scripts/diagnostics/r14_environment.ps1"
            native_file(audit)
            argv += ["-File", str(audit), str(project), str(self.installation["root"]), str(self.installation["machine"]), str(cache)]
        else:
            argv += ["-Command", script(probe, self.installation)]
        if probe.variant == "cache-override":
            env["PSModuleAnalysisCachePath"] = str(cache / "r14-analysis-cache")
        if probe.file_proof == "read":
            (project / "r14-proof.txt").write_bytes(PROOF)

        def proof(raw, code, problem):
            marks = console_marks(raw, FIELDS | ENV_FIELDS if probe.operation == "environment" else FIELDS)
            session = {"stopped": True, "reaped": True, "outputClosed": True, "parentSentinel": SENTINEL in parent,
                       "childExit": code, "outerCleanup": "JOB_CLOSED_AND_REAPED", "input": "REDIRECTED_STARTUP"}
            state, category, evidence = observation(probe, marks, session, verify_file(project) if probe.file_proof else "NOT_RUN",
                                                    code, problem)
            cache_written = bounded_cache(cache / "r14-analysis-cache") if probe.variant == "cache-override" else None
            return state, category, {**evidence, "startupCacheOverride": probe.variant == "cache-override",
                                     "overrideFileObserved": cache_written, **self.shell_provenance()}
        return self.run(probe.name, argv, project, env, PROBE_SECONDS, proof, retain_timeout=True)


SECURITY_FAILURES = {"FILTERED_SENTINEL_PRESENT", "UNEXPECTED_MODULE_IDENTITY"}
EXECUTION_RESULTS = {"RETURNED_SUCCESS", "RETURNED_EXPECTED_FALSE", "RETURNED_TYPED_ERROR", "SEMANTIC_MISMATCH",
                     "ENTERED_NO_RETURN", "ENTRY_NOT_OBSERVED", "TIMEOUT", "RESULT_UNAVAILABLE"}


def security_blocked(rows):
    return any(row["classification"] in SECURITY_FAILURES for row in rows)


def admitted_probe(row, definition, rows, source):
    evidence = row["evidence"]
    session = evidence.get("session", {})
    if not (row["classification"] in EXECUTION_RESULTS and
            row["state"] in {"PASS", "FAIL", "UNRESOLVED"} and type(row["exit"]) is int and
            evidence.get("mode") == definition.mode and evidence.get("operation") == definition.operation and
            evidence.get("command") == definition.command and evidence.get("variant") == definition.variant and
            evidence.get("nativePowerShellSha256") == rows["native-host"]["evidence"]["nativePowerShellSha256"] and
            all(session.get(key) is True for key in ("stopped", "reaped", "outputClosed", "parentSentinel"))):
        return False
    if row["state"] == "PASS":
        if not (evidence.get("semanticValue") == definition.expected and all(evidence.get(key) is True for key in
                ("entered", "operationAboutToExecute", "operationReturned", "semanticObserved", "endObserved")) and row["exit"] == 0 and
                row["classification"] == ("RETURNED_SUCCESS" if definition.expected else "RETURNED_EXPECTED_FALSE")):
            return False
        if definition.positive and evidence.get("positiveInjected") is not True:
            return False
        if definition.file_proof and evidence.get("fileProof") != "EXACT":
            return False
    if definition.variant == "trusted" and row["state"] == "PASS" and evidence.get("importIdentity") is not True:
        return False
    if definition.variant == "inventory" and row["state"] == "PASS" and (
        type(evidence.get("loadedAfter")) is not int or type(evidence.get("loadedBefore")) is not int
    ):
        return False
    if definition.variant == "cache-override" and evidence.get("startupCacheOverride") is not True:
        return False
    if definition.mode != "ordinary":
        build = rows[ASF.step]["evidence"]
        return evidence.get("sourceCommit") == source == build.get("sourceCommit") and evidence.get("binarySha256") == build.get("binarySha256")
    return True


def summarize(ordered, source):
    if [row["step"] for row in ordered] != list(EXPECTED):
        return {"investigation": "INCOMPLETE", "acceptance": "BLOCKED", "controls": "INCOMPLETE", "aggregate": "FAIL"}
    rows = {row["step"]: row for row in ordered}
    selected = optional_probes(rows)
    complete = not security_blocked(ordered)
    required = ("native-host", "marker-parser")
    complete &= all(rows[name]["state"] == "PASS" for name in required)
    complete &= rows["environment"]["state"] == "PASS" and rows["environment"]["evidence"].get("discoverySafe") is True
    for build, expected in ((BASELINE, PRODUCT), (ASF, source)):
        row = rows[build.step]
        proof = row["evidence"]
        complete &= (row["state"] == "PASS" and row["exit"] == 0 and proof.get("sourceCommit") == expected and
                     proof.get("suite") == build.package + "/" + build.test and proof.get("profile") == "debug" and
                     all(re.fullmatch(r"[a-f0-9]{64}", proof.get(key, "")) for key in ("binarySha256", "testSourceSha256")))
    complete &= all(admitted_probe(rows[probe.name], probe, rows, source) for probe in (*BASE, *selected.values()))
    complete &= all(rows[name]["state"] == "NOT_NEEDED" and rows[name]["classification"] == "CONDITION_NOT_MET"
                    and not rows[name]["evidence"] and rows[name]["exit"] is None for name in OPTIONAL if name not in selected)
    original_row = rows["original-acceptance"]
    original_proof = original_row["evidence"]
    original_verified = (original_row["state"] in {"PASS", "FAIL"} and original_row["classification"] == "ORIGINAL_ACCEPTANCE" and
                 original_row["exit"] == (0 if original_row["state"] == "PASS" else 101) and
                 original_proof.get("sourceCommit") == PRODUCT and original_proof.get("test") == ORIGINAL and
                 original_proof.get("binarySha256") == rows[BASELINE.step]["evidence"].get("binarySha256") and
                 original_proof.get("observations", {}).get("ide.ps.parent_sentinel") == 1)
    complete &= original_verified
    controls = all(rows[name]["state"] == "PASS" for name in (
        "asf-expression", "dotnet-filtered", "dotnet-positive", "provider-filtered", "provider-positive",
        "dotnet-file-write", "dotnet-file-read"))
    acceptance = original_row["state"] if original_verified else "BLOCKED"
    valid = complete and controls and acceptance == "PASS" and all(rows[probe.name]["state"] == "PASS" for probe in (*BASE, *selected.values()))
    return {"investigation": "COMPLETE" if complete else "INCOMPLETE", "acceptance": acceptance,
            "controls": "PASS" if controls and complete else "INCOMPLETE", "aggregate": "PASS" if valid else "FAIL"}


def execute(lane):
    rows = []
    host = {**lane.host, "trustedModuleManifestSha256": lane.installation["digests"], "approvedModuleRoot": True,
            "filteredKeyCount": len(lane.parent) + 2, "privateLocalAppDataAllCases": True}
    rows.append(lane.row("native-host", "PASS", "HOST_VERIFIED", 0, evidence=host))
    rows.extend(lane.build(build) for build in BUILDS)
    rows.append(lane.baseline_case("marker-parser"))
    indexed = {row["step"]: row for row in rows}

    def record(row):
        rows.append(row)
        indexed[row["step"]] = row

    for probe in BASE:
        allowed = probe.operation == "environment" or (indexed["environment"]["state"] == "PASS" and not security_blocked(rows))
        record(lane.probe(probe) if allowed else lane.row(probe.name, "BLOCKED", "SECURITY_OR_DISCOVERY_PREREQUISITE"))
    for name in OPTIONAL:
        defined = optional_probes(indexed).get(name)
        if security_blocked(rows) or indexed["environment"]["state"] != "PASS":
            record(lane.row(name, "BLOCKED", "SECURITY_OR_DISCOVERY_PREREQUISITE"))
        elif defined:
            record(lane.probe(defined))
        else:
            record(lane.row(name, "NOT_NEEDED", "CONDITION_NOT_MET"))
    record(lane.baseline_case("original-acceptance") if indexed["environment"]["state"] == "PASS" and not security_blocked(rows)
           else lane.row("original-acceptance", "BLOCKED", "SECURITY_OR_DISCOVERY_PREREQUISITE"))
    result = summarize(rows, lane.source["diagnosticSource"])
    lane.record("aggregate", **result, planned=len(EXPECTED), receipts=len(rows), scope="DIAGNOSTIC_ONLY")
    return 0 if result["aggregate"] == "PASS" else 1


def main():
    head = git(ROOT, "rev-parse", "HEAD").decode("ascii").strip()
    event = parse(bounded_read(Path(os.environ["GITHUB_EVENT_PATH"]), JSON_LIMIT))
    source = {**verify_event(head, os.environ, event), "inputs": exact_inputs(head)}
    with TemporaryDirectory(prefix="asf-d14-private-", dir=os.environ["RUNNER_TEMP"]) as folder, baseline_worktree() as baseline:
        return execute(Lane(source, baseline, Path(folder).resolve(strict=True), emit=lambda line: print(line, flush=True)))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        print('{"schemaVersion":1,"kind":"error","classification":"PROVENANCE_OR_CONTRACT_FAILURE"}')
        sys.exit(1)
