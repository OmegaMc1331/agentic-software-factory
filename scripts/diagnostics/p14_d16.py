"""Run the frozen cache comparison on one native Windows runner."""

import ctypes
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
from p14_d16_cases import (CASES, CONDITIONAL, CREDENTIALS, KNOWN, ORIGINAL, ORIGINAL_INPUT, PARSER, PROOF, SELECTOR, SENTINEL,
                            payload, resolver_audit, startup)
from p14_d16_results import CONTAINMENT, LEAKS, asf_session, console_marks, need, observe
from r15_trust import canonical, installation, stage_modules

PRODUCT = "5ce8420e90860d1a781efd51769d0e12394865ed"
REPO = "OmegaMc1331/agentic-software-factory"
REPO_ID = 1331414491
BRANCH = "codex/v2-p14-d16-diagnostics"
REF = "refs/heads/" + BRANCH
WORKFLOW = ".github/workflows/p14-d16.yml"
TARGET = "x86_64-pc-windows-msvc"
DRIVER_SECONDS = 17 * 60
LOCKS = ("Cargo.lock", "apps/dashboard/package-lock.json", "rust-toolchain.toml", ".node-version")
PTY_CHECKSUM = "b4a596a2b3d2752d94f51fac2d4a96737b8705dddd311a32b9af47211f08671e"
ADDED = {
    WORKFLOW, "crates/factory-ide/tests/r16_powershell.rs",
    "scripts/diagnostics/p14_d16.py", "scripts/diagnostics/p14_d16_cases.py", "scripts/diagnostics/p14_d16_results.py",
    "scripts/diagnostics/r16_cache.ps1", "scripts/diagnostics/r15_trust.py", "scripts/diagnostics/r15_catalog.py",
    "scripts/diagnostics/test_p14_d16.py", "scripts/diagnostics/p14_d16_coverage.test.mjs",
}
PROBE_SECONDS = 18
BUILD_SECONDS = 8 * 60
PARSER_SECONDS = 15
EXPECTED = ("native-host", "module-provenance", "cache-resolver", "probe-build", "marker-parser",
            *(probe.name for probe in CASES), CONDITIONAL.name, "historical-acceptance")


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
            "imageOS": image, "imageVersion": version, "d15ImageRevisionMatch": version == "20261123.321.1" if version else None,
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


def cargo_executable(raw, target):
    matches, finished = [], []
    for line in raw.splitlines():
        if line.startswith(b"{"):
            record = parse(line)
            if record["reason"] == "build-finished":
                finished.append(record["success"])
            if record["reason"] == "compiler-artifact" and record["target"]["name"] == "r16_powershell" and record["target"]["kind"] == ["test"]:
                need(record["profile"]["test"] is True and Path(record["target"]["src_path"]).resolve() == (ROOT / "crates/factory-ide/tests/r16_powershell.rs").resolve())
                matches.append(Path(record["executable"]))
    need(finished == [True] and len(matches) == 1)
    path = matches[0]
    need(path.parent == target / "debug/deps" and re.fullmatch(re.escape("r16_powershell") + r"-[a-f0-9]{16}\.exe", path.name))
    return path


def file_proof(project):
    filename = "terminal-proof.txt"
    path = project / filename
    try:
        canonical(path)
        return "EXACT" if bounded_read(path, 64) == PROOF else "UNEXPECTED"
    except FileNotFoundError:
        return "MISSING"
    except (OSError, ValueError):
        return "UNREADABLE"


def file_state(path):
    try:
        canonical(path.parent)
        data = path.lstat()
        if not is_link(data) and stat.S_ISREG(data.st_mode) and data.st_nlink == 1:
            return "PRESENT"
    except FileNotFoundError:
        # A missing parent is a confinement failure, not a clean cache.
        try:
            canonical(path.parent)
        except (OSError, ValueError):
            return "UNSAFE"
        return "ABSENT"
    except (OSError, ValueError):
        pass
    return "UNSAFE"


@dataclass(frozen=True)
class Layout:
    area: Path

    @property
    def project(self):
        return self.area / "project"

    @property
    def local(self):
        return self.area / "localapp"

    def destination(self, variant):
        return self.local / ("analysis-cache" if variant == "A" else KNOWN)

    def alternate(self, variant):
        return self.destination("B" if variant == "A" else "A")

    def override(self, variant):
        return self.destination(variant) if variant in {"A", "B"} else None

    @classmethod
    def fresh(cls, parent, name):
        need(re.fullmatch(r"[a-z0-9-]{1,48}", name))
        layout = cls(parent / name)
        layout.area.mkdir()
        layout.project.mkdir()
        layout.destination("B").parent.mkdir(parents=True)
        need(layout.clean(parent))
        return layout

    def clean(self, parent):
        return (canonical(self.area).parent == parent and canonical(self.project).parent == self.area and
                all(file_state(self.destination(arm)) == "ABSENT" for arm in ("A", "B")) and
                file_state(self.project / "terminal-proof.txt") == "ABSENT")


def known_folder(local):
    # Read the same Windows folder identity that the approved engine uses.
    buffer = ctypes.create_unicode_buffer(260)
    read = ctypes.WinDLL("shell32", winmode=0x800).SHGetFolderPathW
    read.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint, ctypes.c_wchar_p]
    read.restype = ctypes.c_int
    if read(None, 28, None, 0, buffer) != 0 or not buffer.value:
        return "UNAVAILABLE"
    path = Path(buffer.value)
    if not path.is_absolute():
        return "UNAVAILABLE"
    return "MATCH" if path == local else "OUTSIDE_FIXTURE"


def implicit_allowed(resolver, current_folder_state):
    return resolver["state"] == "PASS" and resolver["classification"] == "KNOWN_FOLDER_RESOLVER_VERIFIED" and current_folder_state == "MATCH"


class Lane:
    def __init__(self, source, folder, *, target=None, offline=False, resource=lambda: True, emit=print):
        self.source, self.folder = source, canonical(folder)
        self.target = target or self.folder / "target"
        self.offline, self.resource, self.emit = offline, resource, emit
        self.deadline = time.monotonic() + DRIVER_SECONDS
        self.native, self.modules, self.binary = None, None, None
        self.keys = recipe_keys(ROOT)
        self.parent = {key: os.environ[key] for key in self.keys if key in os.environ}
        self.parent.update(TMP=str(self.folder), TEMP=str(self.folder))
        self.build_env = {**os.environ, "CARGO_TARGET_DIR": str(self.target), "CARGO_INCREMENTAL": "0", "CARGO_TERM_COLOR": "never",
                          "CARGO_PROFILE_DEV_DEBUG": "0", "CARGO_PROFILE_TEST_DEBUG": "0"}
        for key in ("RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS", "RUST_TEST_THREADS"):
            self.build_env.pop(key, None)

    def record(self, kind, **value):
        line = json.dumps({"schemaVersion": 1, "kind": kind, **self.source, **value}, sort_keys=True, allow_nan=False)
        screen(line.encode("ascii"))
        self.emit(line)

    def row(self, step, state, category, code=None, seconds=None, evidence=None):
        row = {"step": step, "state": state, "classification": category, "exit": code, "seconds": seconds, "evidence": evidence or {}}
        self.record("receipt", **row)
        return row

    def run(self, step, argv, root, env, ceiling, projection, limit=128 * 1024):
        available = self.deadline - time.monotonic()
        if available <= 0:
            return self.row(step, "BLOCKED", "DRIVER_DEADLINE")
        try:
            code, seconds, raw, problem = capture(
                argv, root=root, env=env, ceiling=min(ceiling, available), limit=limit, resource=self.resource,
                progress=lambda elapsed: self.record("heartbeat", step=step, seconds=round(elapsed, 3)),
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            return self.row(step, "FAIL", "PROCESS_CONTAINMENT_FAILURE")
        if problem:
            return self.row(step, "FAIL", problem, code, seconds)
        try:
            state, category, evidence = projection(raw, code)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            state, category, evidence = "FAIL", "INVALID_EVIDENCE", {}
        return self.row(step, state, category, code, seconds, evidence)

    def host(self):
        try:
            native = installation(self.parent)
            host = actual_host(ROOT)
            need(host["nativePowerShellSha256"] == native.shell.digest)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            return self.row("native-host", "FAIL", "NATIVE_ENGINE_PROVENANCE")
        self.native = native
        return self.row("native-host", "PASS", "VERIFIED_NATIVE_ENGINE", 0, evidence={
            **host, "offlineMicrosoftCatalog": True, "engineSha256": {name: part.digest for name, part in native.engine.items()},
        })

    def trusted_modules(self):
        if self.native is None or not self.native.valid():
            return self.row("module-provenance", "BLOCKED", "NATIVE_ENGINE_PROVENANCE")
        try:
            self.modules = stage_modules(self.native, self.folder / "module-store")
        except (OSError, ValueError):
            return self.row("module-provenance", "FAIL", "SYSTEM_MODULE_DEPENDENCY_PROVENANCE")
        return self.row("module-provenance", "PASS", "VERIFIED_SYSTEM_MODULE_MEMBERS", 0, evidence={
            "offlineMicrosoftCatalog": True,
            "verifiedModules": {name: {"manifestSha256": members[0].digest, "nativeAssemblySha256": members[1].digest,
                                      "scriptDependencySha256": members[2].digest if len(members) > 2 else None,
                                      "memberCount": len(members)} for name, members in self.modules.sources.items()},
        })

    def resolver(self):
        if self.native is None or not self.native.valid():
            return self.row("cache-resolver", "BLOCKED", "NATIVE_ENGINE_PROVENANCE")
        layout = Layout.fresh(self.folder, "cache-resolver")
        empty = self.folder / "resolver-empty"
        empty.mkdir()
        child = {**self.parent, "LOCALAPPDATA": str(layout.local), "PSModulePath": str(empty),
                 "PSModuleAnalysisCachePath": str(layout.destination("A"))}
        script = resolver_audit(self.native, empty, layout.local)
        argv = [str(self.native.shell.path), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script]

        def proof(raw, code):
            marks = console_marks(raw, {"RESOLVER": 1, "KNOWN": 2, "REJECTED": 1})
            category = {0: "UNAVAILABLE", 1: "MATCH", 2: "OUTSIDE_FIXTURE"}.get(marks.get("KNOWN"))
            win32 = known_folder(layout.local)
            expected = code == 0 and marks.keys() == {"RESOLVER", "KNOWN"} and marks["RESOLVER"] == 1 and category == win32
            evidence = {"resolverVerified": expected, "engineDefaultLocation": category or "UNOBSERVED",
                        "win32KnownFolder": win32, "auditOverride": "OWNED_EXPLICIT", "ownFixtureCleanedByProcessOwner": True,
                        "nativePowerShellSha256": self.native.shell.digest}
            return (("PASS", "KNOWN_FOLDER_RESOLVER_VERIFIED", evidence) if expected else
                    ("FAIL", "CACHE_RESOLVER_NOT_VERIFIED", evidence))

        return self.run("cache-resolver", argv, layout.project, child, PROBE_SECONDS, proof)

    def build(self):
        need(sha256(git(ROOT, "show", f"{PRODUCT}:Cargo.lock")).hexdigest() == self.source["inputs"]["Cargo.lock"])
        command = ["cargo", "test", "--locked", *(["--offline"] if self.offline else []), "-j", "1", "-p", "factory-ide",
                   "--test", "r16_powershell", "--no-run", "--message-format=json"]

        def proof(raw, code):
            if code:
                return "FAIL", "COMPILATION_FAILURE", {}
            path = cargo_executable(raw, self.target)
            digest = executable_digest(path, 256 * 1024 * 1024)
            self.binary = (path, digest)
            test = ROOT / "crates/factory-ide/tests/r16_powershell.rs"
            return "PASS", "VERIFIED_BUILD", {"binarySha256": digest, "sourceCommit": self.source["diagnosticSource"],
                "testSourceSha256": sha256(bounded_read(test, JSON_LIMIT)).hexdigest(), "suite": "factory-ide/r16_powershell", "profile": "debug"}

        return self.run("probe-build", command, ROOT, self.build_env, BUILD_SECONDS, proof, limit=16 * 1024 * 1024)

    def executable(self):
        if self.binary is not None:
            path, digest = self.binary
            try:
                if executable_digest(path, 256 * 1024 * 1024) == digest:
                    return path, digest
            except (OSError, ValueError):
                pass
        return None

    def parser(self):
        binary = self.executable()
        if binary is None:
            return self.row("marker-parser", "BLOCKED", "BUILD_OR_EXECUTABLE_PROVENANCE")
        path, digest = binary

        def proof(raw, code):
            need(code == 0 and f"test {PARSER} ... ok".encode() in raw.splitlines() and
                 re.search(rb"(?m)^test result: ok\. 1 passed; 0 failed; 0 ignored;", raw))
            return "PASS", "VERIFIED_PARSER", {"binarySha256": digest, "test": PARSER}

        return self.run("marker-parser", [str(path), PARSER, "--exact"], ROOT, self.build_env, PARSER_SECONDS, proof)

    def probe(self, probe, resolver):
        if self.native is None or not self.native.valid() or self.modules is None or not self.modules.valid():
            return self.row(probe.name, "BLOCKED", "CONTROLLED_MODULE_PROVENANCE")
        binary = self.executable()
        if binary is None:
            return self.row(probe.name, "BLOCKED", "BUILD_OR_EXECUTABLE_PROVENANCE")
        path, digest = binary
        try:
            layout = Layout.fresh(self.folder, probe.name)
            search, arm = self.modules.path, probe.variant
            require_known = arm in {"C", "DEFERRED"}
            if require_known:
                win32 = known_folder(layout.local)
                if not implicit_allowed(resolver, win32):
                    return self.row(probe.name, "BLOCKED", "IMPLICIT_CACHE_CONFINEMENT_UNVERIFIED", evidence={
                        "variant": arm, "operation": probe.operation, "knownFolder": win32, "override": "ABSENT_IF_LAUNCHED",
                        "processLaunched": False, "destination": "IMPLICIT_DEFAULT"})
            setup = startup(self.native, search, layout, arm)
            script = payload(probe, self.modules)
            need(layout.clean(self.folder) and len(setup) <= 14000 and 0 < len(script) <= 3800 and not any(ch in script for ch in "\r\n\0"))
            actual_override = layout.override(arm)
            request = {"startup": setup, "search": str(search), "cache": str(actual_override) if actual_override else None, "variant": arm}
            with (layout.project / "r16-launch.json").open("x", encoding="ascii", newline="\n") as dest:
                json.dump(request, dest, ensure_ascii=True)
        except (OSError, TypeError, ValueError):
            return self.row(probe.name, "FAIL", "CACHE_CONFINEMENT_FAILURE")
        parent = {**self.parent, "LOCALAPPDATA": str(layout.local), SENTINEL: "asf-r16-owned-sentinel",
                  "ASF_R16_FIXTURE": str(layout.area), "ASF_R16_PROBE": script}

        def proof(raw, code):
            marks, session = asf_session(raw, code)
            cache = {"destination": {"A": "EXPLICIT_D15_LOCATION", "B": "EXPLICIT_DEFAULT_LOCATION", "C": "IMPLICIT_DEFAULT",
                                     "DEFERRED": "IMPLICIT_DEFAULT"}[arm], "fixtureConfined": True, "parentPresentAtLaunch": True,
                     "initialState": "ABSENT", "postState": file_state(layout.destination(arm)),
                     "alternatePostState": file_state(layout.alternate(arm))}
            exact = file_proof(layout.project) if probe.operation == "compound" else "NOT_RUN"
            state, category, fields = observe(probe, marks, session, cache, exact)
            return state, category, {**fields, "binarySha256": digest, "sourceCommit": self.source["diagnosticSource"],
                                     "nativePowerShellSha256": self.native.shell.digest}

        return self.run(probe.name, [str(path), SELECTOR, "--exact", "--ignored", "--show-output", "--test-threads=1"],
                        layout.project, parent, PROBE_SECONDS, proof)


def dependency(probe, previous):
    if any(row["classification"] in LEAKS for row in previous.values()):
        return "SECURITY_CREDENTIAL_FILTER"
    if any(row["classification"] in CONTAINMENT for row in previous.values()):
        return "SECURITY_CONTAINMENT"
    if previous["cache-resolver"]["state"] != "PASS":
        return "CACHE_RESOLVER_PREREQUISITE"
    if previous["module-provenance"]["state"] != "PASS":
        return "CONTROLLED_MODULE_PROVENANCE"
    if previous["probe-build"]["state"] != "PASS" or previous["marker-parser"]["state"] != "PASS":
        return "BUILD_OR_PARSER_PROVENANCE"
    if probe.variant == "DEFERRED" and any(previous[case.name]["state"] != "PASS" for case in CASES):
        return "PRIMARY_COMPARISON_INCOMPLETE"
    if probe.operation == "compound" and probe.variant != "DEFERRED":
        outcomes = [previous[f"{probe.variant.lower()}-{name}"] for name in CREDENTIALS]
        if any(row["classification"] == "IMPLICIT_CACHE_CONFINEMENT_UNVERIFIED" for row in outcomes):
            return "IMPLICIT_CACHE_CONFINEMENT_UNVERIFIED"
        if any(row["state"] != "PASS" for row in outcomes):
            return "CREDENTIAL_EVIDENCE_PREREQUISITE"
    return None


def summarize(rows, diagnostic):
    need(tuple(rows) == EXPECTED)
    arms = {}
    native = rows["native-host"]["evidence"].get("nativePowerShellSha256")
    binary = rows["probe-build"]["evidence"].get("binarySha256")
    for arm in ("A", "B", "C"):
        subset = [rows[probe.name] for probe in CASES if probe.variant == arm]
        checks = [row for row in subset if row["state"] == "PASS"]
        need(all(row["evidence"]["variant"] == arm and row["evidence"]["nativePowerShellSha256"] == native and
                 row["evidence"]["binarySha256"] == binary and row["evidence"]["sourceCommit"] == diagnostic and
                 row["evidence"]["startupBoundary"] == row["evidence"]["effectiveBoundary"] == 1 and
                 row["evidence"]["operationReturned"] is row["evidence"]["endObserved"] is True for row in checks))
        arms[arm] = "PASS" if len(checks) == len(subset) else "BLOCKED" if all(row["state"] == "BLOCKED" for row in subset) else "INCOMPLETE"
    outcome = ("CREDENTIAL_SECURITY_FAILURE" if any(row["classification"] in LEAKS for row in rows.values()) else
               "ALL_CACHE_ARMS_COMPLETE" if set(arms.values()) == {"PASS"} else
               "POSITIVE_BASELINE_UNAVAILABLE" if arms["A"] != "PASS" else "EXPLICIT_ARMS_COMPLETE_IMPLICIT_BLOCKED"
               if arms["B"] == "PASS" and arms["C"] == "BLOCKED" else "CAUSAL_COMPARISON_INCOMPLETE")
    deferred = rows[CONDITIONAL.name]["state"]
    return {"arms": arms, "cacheComparison": outcome, "conditionalAutoload": deferred, "historicalAcceptance": "BLOCKED",
            "planned": len(EXPECTED), "receipts": len(rows), "scope": "DIAGNOSTIC_ONLY",
            "aggregate": "PASS" if outcome == "ALL_CACHE_ARMS_COMPLETE" and deferred == "PASS" else "FAIL"}


def execute(lane):
    rows = {}

    def record(row):
        rows[row["step"]] = row

    record(lane.host())
    record(lane.trusted_modules())
    record(lane.resolver())
    for step, run in (("probe-build", lane.build), ("marker-parser", lane.parser)):
        contained = not any(row["classification"] in CONTAINMENT for row in rows.values())
        record(run() if contained else lane.row(step, "BLOCKED", "SECURITY_CONTAINMENT"))
    for probe in (*CASES, CONDITIONAL):
        reason = dependency(probe, rows)
        if reason == "IMPLICIT_CACHE_CONFINEMENT_UNVERIFIED":
            # The compound case has the same pre-launch block as the other C cases.
            details = rows[f"{probe.variant.lower()}-expression"]["evidence"]
            record(lane.row(probe.name, "BLOCKED", reason, evidence={**details, "operation": probe.operation}))
        elif reason:
            record(lane.row(probe.name, "NOT_NEEDED" if reason == "PRIMARY_COMPARISON_INCOMPLETE" else "BLOCKED", reason))
        else:
            record(lane.probe(probe, rows["cache-resolver"]))
    record(lane.row("historical-acceptance", "BLOCKED", "ORIGINAL_DISCOVERY_NOT_AUTHORIZED", evidence={
        "test": ORIGINAL, "suite": "factory-ide/services", "sourceCommit": PRODUCT, "processLaunched": False}))
    aggregate = summarize(rows, lane.source["diagnosticSource"])
    lane.record("aggregate", **aggregate)
    return 0 if aggregate["aggregate"] == "PASS" else 1


def main():
    head = git(ROOT, "rev-parse", "HEAD").decode("ascii").strip()
    event = parse(bounded_read(Path(os.environ["GITHUB_EVENT_PATH"]), JSON_LIMIT))
    source = {**verify_event(head, os.environ, event), "inputs": exact_inputs(head)}
    runner_temp = canonical(Path(os.environ["RUNNER_TEMP"]))
    with TemporaryDirectory(prefix="asf-d16-private-", dir=runner_temp) as folder:
        return execute(Lane(source, Path(folder), emit=lambda line: print(line, flush=True)))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        print('{"schemaVersion":1,"kind":"error","classification":"PROVENANCE_OR_CONTRACT_FAILURE"}')
        sys.exit(1)
