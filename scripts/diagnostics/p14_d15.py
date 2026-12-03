"""Run the bounded, source-bound D15 Windows cmdlet and provider comparison."""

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
from ci_privacy import JSON_LIMIT, OID, is_link, parse, bounded_read, screen
from package import verify_machine
from p14_d15_cases import BY_NAME, CREDENTIALS, FIELDS, LEAKS, MODULE_FOR, ORIGINAL_INPUT, PROBES, PROOF, SENTINEL, script, startup
from p14_d15_results import ORIGINAL, SELECTOR, asf_session, console_marks, need, observation, original
from p14_d15_roots import classify, eligible_original
from r15_trust import canonical, installation, stage_modules

PRODUCT = "5ce8420e90860d1a781efd51769d0e12394865ed"
REPO = "OmegaMc1331/agentic-software-factory"
REPO_ID = 1331414491
BRANCH = "codex/v2-p14-d15-diagnostics"
REF = "refs/heads/" + BRANCH
WORKFLOW = ".github/workflows/p14-d15.yml"
TARGET = "x86_64-pc-windows-msvc"
DRIVER_SECONDS = 27 * 60
LOCKS = ("Cargo.lock", "apps/dashboard/package-lock.json", "rust-toolchain.toml", ".node-version")
PTY_CHECKSUM = "b4a596a2b3d2752d94f51fac2d4a96737b8705dddd311a32b9af47211f08671e"
ADDED = {
    WORKFLOW, "crates/factory-ide/tests/r15_powershell.rs",
    "scripts/diagnostics/p14_d15.py", "scripts/diagnostics/p14_d15_cases.py",
    "scripts/diagnostics/p14_d15_results.py", "scripts/diagnostics/p14_d15_roots.py", "scripts/diagnostics/r15_environment.ps1",
    "scripts/diagnostics/p14_d15_coverage.test.mjs", "scripts/diagnostics/test_p14_d15.py",
    "scripts/diagnostics/r15_trust.py", "scripts/diagnostics/r15_catalog.py",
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
ASF = Build("probe-build", "factory-ide", "r15_powershell", 300)
BUILDS = (BASELINE, ASF)
BOUNDARIES = {"no-modules": "no-module-boundary", "system-modules": "system-module-boundary"}
EXPECTED = ("native-host", "historical-audit", *(build.step for build in BUILDS), "marker-parser", "module-provenance",
            *BOUNDARIES.values(), *(probe.name for probe in PROBES), "historical-acceptance")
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
    original_rust = git(ROOT, "show", f"{PRODUCT}:crates/factory-ide/tests/services.rs").decode()
    actual = original_rust.split("async fn " + ORIGINAL + "()", 1)[1]
    literals = re.search(r"process\.write\(concat!\(\s*((?:\"[^\"\n]*\",?\s*)+)\)\.as_bytes\(\)\)", actual)
    need(literals is not None and tuple(json.loads(item) for item in re.findall(r'\"[^\"\n]*\"', literals[1])) == ORIGINAL_INPUT)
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
    with TemporaryDirectory(prefix="d15-baseline-", dir=scratch) as area:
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


def file_proof(project, kind):
    filename = "terminal-proof.txt" if kind == "original" else "r15-proof.txt"
    path = project / filename
    try:
        canonical(path)
        return "EXACT" if bounded_read(path, 64) == PROOF else "UNEXPECTED"
    except FileNotFoundError:
        return "MISSING"
    except (OSError, ValueError):
        return "UNREADABLE"


class Lane:
    def __init__(self, source, baseline, folder, *, target=None, offline=False, resource=lambda: True, emit=print):
        self.source, self.baseline, self.folder = source, baseline, canonical(folder)
        self.target = target or folder / "target"
        self.offline, self.resource, self.emit = offline, resource, emit
        self.deadline = time.monotonic() + DRIVER_SECONDS
        self.binaries, self.modules, self.native = {}, None, None
        self.keys = recipe_keys(baseline)
        self.parent = {key: os.environ[key] for key in self.keys if key in os.environ}
        self.parent.update(TMP=str(folder), TEMP=str(folder))
        self.env = {**os.environ, "CARGO_TARGET_DIR": str(self.target), "CARGO_INCREMENTAL": "0", "CARGO_TERM_COLOR": "never",
                    "CARGO_PROFILE_DEV_DEBUG": "0", "CARGO_PROFILE_TEST_DEBUG": "0"}
        for key in ("RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS", "RUST_TEST_THREADS"):
            self.env.pop(key, None)
        self.empty = folder / "no-modules"
        self.empty.mkdir()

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

    def host(self):
        try:
            self.native = installation(self.parent)
            host = actual_host(self.baseline)
            need(host["nativePowerShellSha256"] == self.native.shell.digest)
        except (OSError, ValueError, subprocess.SubprocessError):
            self.native = None
            return self.row("native-host", "FAIL", "NATIVE_ENGINE_PROVENANCE")
        return self.row("native-host", "PASS", "VERIFIED_NATIVE_ENGINE", 0, evidence={
            **host, "offlineMicrosoftCatalog": True, "engineSha256": {name: member.digest for name, member in self.native.engine.items()},
            "portablePty": "0.9.0", "portablePtyChecksum": PTY_CHECKSUM,
        })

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
            need(canonical(item).is_relative_to(self.folder))
        env = {**self.parent, "LOCALAPPDATA": str(cache), SENTINEL: "asf-r15-owned-fixture",
               "ASF_P14_PUBLIC_CI": "1"}
        return area, project, cache, env

    def filtered(self, parent):
        environment = {key: parent[key] for key in self.keys if key in parent}
        need(SENTINEL in parent and SENTINEL not in environment and
             not {"PSModulePath", "PSModuleAnalysisCachePath"} & environment.keys())
        return {**environment, "PYTHONUNBUFFERED": "1"}

    def preflight_modules(self):
        if self.native is None or not self.native.valid():
            return self.row("module-provenance", "BLOCKED", "NATIVE_ENGINE_PROVENANCE")
        try:
            self.modules = stage_modules(self.native, self.folder / "module-store")
        except (OSError, ValueError):
            return self.row("module-provenance", "FAIL", "SYSTEM_MODULE_DEPENDENCY_PROVENANCE")
        return self.row("module-provenance", "PASS", "VERIFIED_SYSTEM_MODULE_MEMBERS", 0, evidence={
            "offlineMicrosoftCatalog": True,
            "verifiedModules": {name: {"manifestSha256": members[0].digest,
                "nativeAssemblySha256": members[1].digest, "scriptDependencySha256": members[2].digest if len(members) > 2 else None,
                "memberCount": len(members)} for name, members in self.modules.sources.items()},
        })

    def audit(self, name="historical-audit", sample=None):
        if self.native is None or not self.native.valid():
            return self.row(name, "BLOCKED", "NATIVE_ENGINE_PROVENANCE")
        _, project, cache, parent = self.fixture(name)
        argv = [str(self.native.shell.path), "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
                str(canonical(ROOT / "scripts/diagnostics/r15_environment.ps1")), str(project),
                str(self.native.home / "Modules"), str(self.native.machine), str(cache)]
        if sample is not None:
            need(self.offline)
            argv += ["-SyntheticRoots", sample]

        def proof(raw, code, _problem):
            if code:
                return "FAIL", "READ_ONLY_AUDIT_FAILED", {}
            details = classify(raw)
            accepted = details["d14Predicate"]["discoverySafe"]
            return ("PASS" if accepted else "FAIL", "HISTORICAL_DISCOVERY_SAFE" if accepted else "HISTORICAL_DISCOVERY_REJECTED", {
                **details, "recipe": "D14_FILTERED_DISPOSABLE_LOCALAPPDATA", "readOnlyDiscovery": True,
                "nativePowerShellSha256": self.native.shell.digest, "cleanup": "JOB_CLOSED_AND_REAPED",
            })
        return self.run(name, argv, project, self.filtered(parent), PROBE_SECONDS, proof)

    def boundary(self, scope):
        name = BOUNDARIES[scope]
        search = self.safe_search(scope)
        if search is None:
            return self.row(name, "BLOCKED", "CONTROLLED_SEARCH_PROVENANCE")
        _, project, directory, parent = self.fixture(name)
        cache = directory / "analysis-cache"
        environment = self.controlled_env(parent, search, cache)
        command = startup(self.native, search, cache, project, autoload=scope == "system-modules")
        argv = [str(self.native.shell.path), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command]

        def proof(raw, code, _problem):
            marks = console_marks(raw, FIELDS)
            good = marks == {"BOUNDARY": 1, "READY": 1} and code == 0
            return ("PASS" if good else "FAIL", "VERIFIED_EFFECTIVE_SEARCH" if good else "CONTROLLED_BOUNDARY_FAILED", {
                "scope": scope, "startupBoundary": marks.get("BOUNDARY"), "ready": marks.get("READY") == 1,
                "nativePowerShellSha256": self.native.shell.digest, "cleanup": "JOB_CLOSED_AND_REAPED",
            })
        return self.run(name, argv, project, environment, PROBE_SECONDS, proof)

    def safe_search(self, scope):
        try:
            if self.native is None or not self.native.valid():
                return None
            if scope == "no-modules":
                return self.empty if not list(canonical(self.empty).iterdir()) else None
            return self.modules.path if self.modules and self.modules.valid() else None
        except (OSError, ValueError):
            return None

    def controlled_env(self, parent, search, cache):
        need(not cache.exists() and canonical(cache.parent).is_relative_to(self.folder) and
             canonical(search).parent == self.folder and not any(delimiter in str(search) for delimiter in ";\r\n"))
        return {**self.filtered(parent), "PSModulePath": str(search), "PSModuleAnalysisCachePath": str(cache)}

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
        build = BASELINE if name == "historical-acceptance" else ASF
        executable = self.binary(build)
        if executable is None:
            return self.row(name, "BLOCKED", "BUILD_OR_EXECUTABLE_PROVENANCE")
        path, provenance = executable

        def proof(raw, code, _problem):
            if build == BASELINE:
                state, category, evidence = original(raw, code)
                evidence["recipe"] = "D14_FILTERED_DISPOSABLE_LOCALAPPDATA"
            else:
                test = b"r15_marker_projection_preserves_boundaries"
                need(code == 0 and b"test " + test + b" ... ok" in raw.splitlines() and
                     re.search(rb"(?m)^test result: ok\. 1 passed; 0 failed; 0 ignored;", raw))
                state, category, evidence = "PASS", "VERIFIED_PARSER_TEST", {"test": test.decode()}
            return state, category, {**evidence, **provenance}
        _, project, _, env = self.fixture(name)
        selector = ORIGINAL if build == BASELINE else "r15_marker_projection_preserves_boundaries"
        return self.run(name, [str(path), selector, "--exact", "--show-output", "--test-threads=1"], project, env,
                        ORIGINAL_SECONDS if build == BASELINE else 15, proof)

    def can_run_historical(self, audit):
        if (self.native is None or not self.native.valid() or self.modules is None or not self.modules.valid()
                or audit["state"] != "PASS" or not eligible_original(audit["evidence"])):
            return False
        # The unmodified original has no pre-import handshake. Its baseline
        # search must contain no populated unverified root or PSReadLine fallback.
        try:
            system = canonical(self.native.home / "Modules")
            return not any((system / name).exists() for name in ("PSReadLine", "PSConsoleHostReadLine")) and all(
                not is_link(item.lstat()) and (not item.name.lower().startswith(("microsoft.powershell.management",
                    "microsoft.powershell.utility")) or item.name in self.modules.sources)
                for item in system.iterdir()
            )
        except (OSError, ValueError):
            return False

    def probe(self, probe):
        search = self.safe_search(probe.scope)
        if search is None:
            return self.row(probe.name, "BLOCKED", "CONTROLLED_SEARCH_PROVENANCE")
        executable = self.binary(ASF) if probe.mode != "ordinary" else None
        if probe.mode != "ordinary" and executable is None:
            return self.row(probe.name, "BLOCKED", "BUILD_OR_EXECUTABLE_PROVENANCE")
        area, project, directory, env = self.fixture(probe.name)
        cache = directory / "analysis-cache"
        payload = script(probe, self.modules)
        start = startup(self.native, search, cache, project, payload if probe.mode != "interactive" else None,
                        autoload=probe.scope == "system-modules")
        if probe.file_proof == "read":
            (project / "r15-proof.txt").write_bytes(PROOF)
        if probe.mode == "ordinary":
            provenance = {}
            command = [str(self.native.shell.path), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", start]
            env = self.controlled_env(env, search, cache)
        else:
            path, provenance = executable
            self.controlled_env(env, search, cache)  # Check the same path contract before handing it to the launcher.
            (project / "r15-launch.json").write_text(json.dumps({"startup": start, "search": str(search), "cache": str(cache)}),
                                                     encoding="ascii", newline="\n")
            env.update(ASF_R15_FIXTURE=str(area), ASF_R15_MODE=probe.mode, ASF_R15_PROBE=payload)
            command = [str(path), SELECTOR, "--exact", "--ignored", "--show-output", "--test-threads=1"]

        def proof(raw, code, problem):
            if probe.mode == "ordinary":
                marks = console_marks(raw, FIELDS)
                session = {"stopped": True, "reaped": True, "outputClosed": True, "childExit": code,
                           "outerCleanup": "JOB_CLOSED_AND_REAPED", "productionIdeFilter": False}
            else:
                marks, session = asf_session(raw, code, probe)
                session["productionIdeFilter"] = marks.get("LAUNCH") == 1 and session.get("parentSentinel") is True
            result = file_proof(project, probe.file_proof) if probe.file_proof else "NOT_RUN"
            state, category, evidence = observation(probe, marks, session, result, code, problem)
            return state, category, {**evidence, **provenance, "nativePowerShellSha256": self.native.shell.digest,
                                     "recipe": "D15_OWNED_TEMP_LOCALAPPDATA_CACHE_AND_CONTROLLED_SEARCH"}
        return self.run(probe.name, command, project, env, PROBE_SECONDS, proof, retain_timeout=probe.mode == "ordinary")


STOP_CLASS = {"CONTROLLED_BOUNDARY_FAILED", "UNEXPECTED_MODULE_IDENTITY", "CONTROLLED_SEARCH_PROVENANCE",
              "CONTROLLED_LAUNCH_FAILED"}
CONTAINMENT = {"CLEANUP_FAILURE", "DESCENDANT_CLEANUP_UNVERIFIED", "CAPTURE_OR_CONTAINMENT_FAILURE"}


def blocked(probe, prior):
    if any(row["classification"] in LEAKS for row in prior.values()):
        return "SECURITY_CREDENTIAL_FILTER"
    if any(row["classification"] in CONTAINMENT for row in prior.values()):
        return "SECURITY_PROCESS_CONTAINMENT"
    boundary = prior[BOUNDARIES[probe.scope]]
    if boundary["state"] != "PASS":
        return "CONTROLLED_ENVIRONMENT_PREREQUISITE"
    if any(row["classification"] in STOP_CLASS for name, row in prior.items()
           if name in BY_NAME and BY_NAME[name].scope == probe.scope):
        return "CONTROLLED_SCOPE_INVALIDATED"
    if probe.mode != "ordinary" and prior[ASF.step]["state"] != "PASS":
        return "BUILD_OR_EXECUTABLE_PROVENANCE"
    if probe.operation == "acceptance" and not all(prior[name]["state"] == "PASS" for name in CREDENTIALS):
        return "CREDENTIAL_EVIDENCE_PREREQUISITE"
    return None


def summarize(rows, source):
    if [row["step"] for row in rows] != list(EXPECTED):
        return {"historicalDiscovery": "INCOMPLETE", "investigation": "INCOMPLETE", "historicalAcceptance": "BLOCKED",
                "controlledAcceptance": "BLOCKED", "aggregate": "FAIL"}
    indexed = {row["step"]: row for row in rows}
    history = indexed["historical-audit"]
    phases = all(indexed[name]["state"] == "PASS" for name in (
        "native-host", "baseline-build", "probe-build", "marker-parser", "module-provenance", *BOUNDARIES.values(),
        *(probe.name for probe in PROBES)))
    for probe in PROBES:
        row = indexed[probe.name]
        body = row["evidence"]
        session = body.get("session", {})
        phases &= (row["exit"] == 0 and body.get("nativePowerShellSha256") ==
                   indexed["native-host"]["evidence"].get("nativePowerShellSha256") and
                   body.get("startupBoundary") == body.get("effectiveBoundary") == 1 and
                   body.get("semanticValue") == probe.expected and body.get("endObserved") is True and
                   all(session.get(key) is True for key in ("stopped", "reaped", "outputClosed")) and
                   (not probe.command or body.get("moduleIdentity") == MODULE_FOR[probe.command]) and
                   (probe.mode == "ordinary" or (session.get("productionIdeFilter") is session.get("descendantReaped") is True
                      and body.get("sourceCommit") == source and body.get("binarySha256") ==
                      indexed[ASF.step]["evidence"].get("binarySha256"))))
    actual_history = ("SAFE" if history["state"] == "PASS" else "REJECTED"
                      if history["classification"] == "HISTORICAL_DISCOVERY_REJECTED" else "INCOMPLETE")
    original_row = indexed["historical-acceptance"]
    accepted = original_row["state"] == "PASS" and original_row["evidence"].get("sourceCommit") == PRODUCT
    return {"historicalDiscovery": actual_history, "investigation": "CONTROLLED_COMPLETE" if phases else "INCOMPLETE",
            "historicalAcceptance": original_row["state"], "controlledAcceptance": indexed["controlled-acceptance"]["state"],
            "aggregate": "PASS" if phases and accepted and actual_history == "SAFE" else "FAIL"}


def execute(lane):
    rows = []
    indexed = {}

    def record(row):
        rows.append(row)
        indexed[row["step"]] = row

    def contained(name, run):
        if any(row["classification"] in CONTAINMENT for row in rows):
            return lane.row(name, "BLOCKED", "SECURITY_PROCESS_CONTAINMENT")
        return run()

    record(lane.host())
    record(lane.audit())
    for build in BUILDS:
        record(contained(build.step, lambda: lane.build(build)))
    record(contained("marker-parser", lambda: lane.baseline_case("marker-parser")))
    record(lane.preflight_modules())
    for scope in BOUNDARIES:
        record(contained(BOUNDARIES[scope], lambda: lane.boundary(scope)))
    for probe in PROBES:
        reason = blocked(probe, indexed)
        record(lane.row(probe.name, "BLOCKED", reason) if reason else lane.probe(probe))
    last = "historical-acceptance"
    if any(row["classification"] in LEAKS for row in rows):
        record(lane.row(last, "BLOCKED", "SECURITY_CREDENTIAL_FILTER"))
    elif any(row["classification"] in CONTAINMENT for row in rows):
        record(lane.row(last, "BLOCKED", "SECURITY_PROCESS_CONTAINMENT"))
    elif not all(indexed[name]["state"] == "PASS" for name in CREDENTIALS):
        record(lane.row(last, "BLOCKED", "CREDENTIAL_EVIDENCE_PREREQUISITE"))
    elif (any(row["classification"] in STOP_CLASS for name, row in indexed.items()
              if name in BY_NAME and BY_NAME[name].scope == "system-modules") or
          not lane.can_run_historical(indexed["historical-audit"])):
        record(lane.row(last, "BLOCKED", "HISTORICAL_SEARCH_NOT_AUTHORIZED"))
    else:
        record(lane.baseline_case(last))
    result = summarize(rows, lane.source["diagnosticSource"])
    lane.record("aggregate", **result, planned=len(EXPECTED), receipts=len(rows), scope="DIAGNOSTIC_ONLY")
    return 0 if result["aggregate"] == "PASS" else 1


def main():
    head = git(ROOT, "rev-parse", "HEAD").decode("ascii").strip()
    event = parse(bounded_read(Path(os.environ["GITHUB_EVENT_PATH"]), JSON_LIMIT))
    source = {**verify_event(head, os.environ, event), "inputs": exact_inputs(head)}
    with TemporaryDirectory(prefix="asf-d15-private-", dir=os.environ["RUNNER_TEMP"]) as folder, baseline_worktree() as baseline:
        return execute(Lane(source, baseline, Path(folder).resolve(strict=True), emit=lambda line: print(line, flush=True)))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        print('{"schemaVersion":1,"kind":"error","classification":"PROVENANCE_OR_CONTRACT_FAILURE"}')
        sys.exit(1)
