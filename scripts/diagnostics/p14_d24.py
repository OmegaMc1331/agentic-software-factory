"""Run the D24 Intel toolchain and dual-source terminal checks."""

from dataclasses import dataclass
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
import tomllib

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts/v2_p14"), str(Path(__file__).resolve().parent)]
from ci_capture import MAX_LOG, capture, child_environment
from ci_privacy import is_link
from package import verify_machine
from p14_d24_cleanup import COUNTS, RESULTS, CleanupError, Workspace, present
from p14_d24_intel import EXECUTE_RUSTUP, RUSTUP_EXECVE_FAILED, RustupError, discover, provenance_deadline

CANDIDATE = "52bc1bd99d624bf7b463393007143d7c3ae9f0cb"
R21 = "cbc2858d100ccc7ea387432ad3c5b0f397b8af8b"
REF = "refs/heads/codex/v2-p14-d24-diagnostics"
CANDIDATE_NPM_LOCK_SHA256 = "efa9e139c89f16dc633714026c218e5cc35f1a1fa941853a22ed358311fac0fd"
REPOSITORY = "OmegaMc1331/agentic-software-factory"
REPOSITORY_ID = "1331414491"
TARGET = "x86_64-apple-darwin"
VERSION = "1.99.1"
DIST_SERVER = "https://static.rust-lang.org"
COMPONENTS = ("cargo", "clippy", "rust-std", "rustc", "rustfmt")
VERSION_LINE = r"([0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}) \(([a-f0-9]{9}) ([0-9]{4}-[0-9]{2}-[0-9]{2})\)"
BREW_DATE_VERSION = re.compile(r"rustup ([0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}) \([0-9]{4}-[0-9]{2}-[0-9]{2}\)")
DISCOVERY_SECONDS = 20
RECHECK_SECONDS = 8
TOTAL = 3720
BUDGET = {
    "source": 60, "runner": 15, "toolchain": 300,
    "runtime-build": 840, "runtime-inventory": 20,
    "runtime-baseline-build": 840, "runtime-baseline-inventory": 20,
    "runtime-serial": 150, "runtime-normal": 150, "pty-baseline-contended": 120,
    "pty-fresh": 90, "pty-contended": 120, "cleanup": 120,
}
FRESH = tuple(f"pty-fresh-{index}" for index in range(1, 6))
CONTENDED = tuple(f"pty-contended-{index}" for index in range(1, 6))
RECEIPTS = (
    "source", "runner", "toolchain",
    "runtime-baseline-build", "runtime-baseline-inventory", "runtime-build", "runtime-inventory",
    "runtime-serial", "runtime-normal", "pty-baseline-contended", *FRESH, *CONTENDED, "cleanup",
)
SHA = re.compile(r"[a-f0-9]{40}")
PORTABLE = re.compile(r"[a-zA-Z0-9_.-]{1,60}")
LOCK = "apps/dashboard/package-lock.json"


@dataclass(frozen=True)
class ProcessObservation:
    exit: int | None
    seconds: float
    problem: str | None
    cleanup: str

def tool_environment(parent):
    # Cargo can use environment settings even with an explicit compiler path.
    # Keep the existing runner-channel exclusions and discard inherited toolchain choices.
    network_overrides = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE",
                         "SSL_CERT_DIR", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE"}
    return {key: value for key, value in child_environment(parent).items()
            if not key.upper().startswith(("RUST", "CARGO", "DYLD_")) and key.upper() not in network_overrides}


class Rejected(ValueError):
    def __init__(self, code, evidence=None, *, result=None):
        self.code, self.evidence, self.result = code, evidence, result


def require(condition, code="EVIDENCE_REJECTED"):
    if not condition:
        raise Rejected(code)


def stage_budget(step):
    return BUDGET[step.rsplit("-", 1)[0] if step in FRESH + CONTENDED else step]


def emit(value):
    print(json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False), flush=True)


def runner_identity(env):
    require((platform.system(), platform.machine(), env.get("RUNNER_ENVIRONMENT")) ==
            ("Darwin", "x86_64", "github-hosted"), "RUNNER_PLATFORM_REJECTED")
    version = platform.mac_ver()[0]
    require(re.fullmatch(r"15(?:\.[0-9]{1,3}){1,2}", version or ""), "RUNNER_BUILD_REJECTED")
    detail = {"osVersion": version}
    for key in ("ImageOS", "ImageVersion", "RUNNER_VERSION"):
        if env.get(key) and PORTABLE.fullmatch(env[key]):
            detail[key] = env[key]
    return detail | {"label": "macos-15-intel", "architecture": "x86_64", "python": platform.python_version()}


def digest(path, target=None):
    info = path.lstat()
    require(not is_link(info) and path.is_file() and path.resolve(strict=True) == path and
            0 < info.st_size <= 256 << 20, "EXECUTABLE_PROVENANCE_REJECTED")
    with path.open("rb") as stream:
        if target:
            verify_machine(stream.read(65536), target)
            stream.seek(0)
        return file_digest(stream, "sha256").hexdigest()


class Lane:
    def __init__(self, parent):
        self.lane = "intel"
        self.parent = parent
        self.env = {key: value for key, value in tool_environment(parent).items()
                    if not key.upper().startswith(("GIT_CONFIG", "PYTHON")) and
                    key.upper() not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                                        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE"}}
        self.env["GIT_NO_REPLACE_OBJECTS"] = "1"
        self.source = ROOT
        self.work = None
        self.worktree = None
        self.workspace = None
        self.rows = {}
        self.started = time.monotonic()
        self.deadline = self.started + TOTAL
        self.target = TARGET
        self.git = "/usr/bin/git"

    def remaining(self, step, since):
        return max(0, min(stage_budget(step) - (time.monotonic() - since),
                          self.deadline - time.monotonic() - (125 if step != "cleanup" else 0)))

    def command(self, args, *, cwd=None, timeout, env=None, progress=None, capture_dir=None):
        if timeout <= 0:
            return ProcessObservation(None, 0.0, "TIMEOUT", "NO_PROCESS"), b""
        environment = self.env if env is None else env
        control = self.workspace.control if self.workspace else self.work
        with tempfile.TemporaryDirectory(prefix="capture-", dir=capture_dir or control) as private:
            log = Path(private) / "output"
            row = capture(list(map(str, args)), log, cwd=cwd or self.source, environment=environment,
                          timeout=timeout, limit=MAX_LOG)
            cleanup = "PROCESS_GROUP_SUPERVISED" if row.problem != "SCREENING_ERROR" else "UNVERIFIED"
            return ProcessObservation(row.exit, row.seconds, row.problem, cleanup), log.read_bytes() if log.exists() else b""

    def check(self, args, *, timeout=10, cwd=None, env=None, code=None):
        status, raw = self.command(args, cwd=cwd, timeout=timeout, env=env)
        if status.exit != 0 or status.problem:
            raise Rejected(code or status.problem or "NONZERO_EXIT",
                           {"process": {"exit": status.exit, "seconds": status.seconds, "problem": status.problem,
                                        "cleanup": status.cleanup}})
        return raw

    def row(self, step, state, code, *, began=None, result=None, evidence=None):
        require(step in RECEIPTS and step not in self.rows)
        row = {"kind": "receipt", "schemaVersion": 1, "lane": self.lane, "step": step, "state": state,
               "classification": code, "exit": result.exit if result else None,
               "seconds": round(time.monotonic() - began, 3) if began is not None else None,
               "processCleanup": result.cleanup if result else None, "evidence": evidence}
        self.rows[step] = row
        emit(row)

    def step(self, step, operation, *, depends=()):
        if any(self.rows.get(key, {}).get("state") != "PASS" for key in depends):
            self.row(step, "BLOCKED", "PREREQUISITE_FAILED", evidence={
                "prerequisites": [key for key in depends if self.rows.get(key, {}).get("state") != "PASS"]})
            return None
        began = time.monotonic()
        try:
            result, evidence = operation(began)
        except Rejected as error:
            self.row(step, "FAIL", error.code, began=began, result=error.result, evidence=error.evidence)
            return None
        except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.SubprocessError):
            self.row(step, "FAIL", "EVIDENCE_REJECTED", began=began)
            return None
        failure = (result.problem or ("NONZERO_EXIT" if result.exit != 0 else None)) if result else None
        self.row(step, "FAIL" if failure else "PASS", failure or "VERIFIED", began=began,
                 result=result, evidence=evidence)
        return evidence if not failure else None

    def verify_source(self, began):
        require(self.git and self.parent.get("GITHUB_REPOSITORY") == REPOSITORY and
                self.parent.get("GITHUB_REPOSITORY_ID") == REPOSITORY_ID and self.parent.get("GITHUB_REF") == REF and
                self.parent.get("GITHUB_EVENT_NAME") == "push" and self.parent.get("GITHUB_RUN_ATTEMPT") == "1",
                "TRIGGER_REJECTED")
        require(Path(self.parent["GITHUB_EVENT_PATH"]).stat().st_size <= 1 << 20, "TRIGGER_REJECTED")
        event = json.loads(Path(self.parent["GITHUB_EVENT_PATH"]).read_bytes())
        head = self.parent.get("GITHUB_SHA", "")
        require(event.get("created") is True and event.get("deleted") is False and event.get("ref") == REF and
                SHA.fullmatch(head) and event.get("after") == head, "TRIGGER_REJECTED")
        hashes = self.check([self.git, "rev-parse", "HEAD", "HEAD^", "HEAD^^", f"{CANDIDATE}^{{tree}}", "HEAD^{tree}"],
                            timeout=8).decode("ascii").splitlines()
        require(hashes[:3] == [head, CANDIDATE, R21] and len(hashes) == 5 and all(SHA.fullmatch(h) for h in hashes[3:]),
                "SOURCE_REJECTED")
        self.verify_checkout(ROOT, head, hashes[4], self.remaining("source", began))
        self.worktree = self.work / "source"
        self.check([self.git, "-c", "core.autocrlf=false", "worktree", "add", "--detach",
                    str(self.worktree), CANDIDATE], cwd=ROOT, timeout=self.remaining("source", began), code="SOURCE_REJECTED")
        self.verify_checkout(self.worktree, CANDIDATE, hashes[3], self.remaining("source", began))
        changed = self.check([self.git, "diff", "--no-renames", "--name-only", CANDIDATE, head, "--", "crates"],
                             cwd=ROOT, timeout=min(8, self.remaining("source", began))).decode("ascii").splitlines()
        require(changed == ["crates/factory-runtime/src/lib.rs", "crates/factory-runtime/src/pty_diagnostics.rs"],
                "SOURCE_REJECTED")
        cargo_lock = (self.worktree / "Cargo.lock").read_bytes()
        for checkout in {self.source, self.worktree}:
            pin = tomllib.loads((checkout / "rust-toolchain.toml").read_text(encoding="utf-8"))["toolchain"]
            require(pin == {"channel": VERSION, "profile": "minimal", "components": ["clippy", "rustfmt"]} and
                    sha256((checkout / LOCK).read_bytes()).hexdigest() == CANDIDATE_NPM_LOCK_SHA256 and
                    (checkout / "Cargo.lock").read_bytes() == cargo_lock, "SOURCE_PIN_REJECTED")
        return None, {"candidate": CANDIDATE, "candidateTree": hashes[3], "diagnostic": head,
                      "diagnosticTree": hashes[4],
                      "executedSource": head, "runtimeSources": {"baseline": CANDIDATE, "instrumented": head},
                      "npmLockSha256": CANDIDATE_NPM_LOCK_SHA256,
                      "cargoLockSha256": sha256(cargo_lock).hexdigest()}

    def verify_checkout(self, checkout, commit, tree, timeout):
        require(checkout.resolve(strict=True) == checkout and SHA.fullmatch(commit) and SHA.fullmatch(tree) and
                not is_link(checkout.lstat()), "SOURCE_REJECTED")
        deadline = time.monotonic() + min(timeout, 16)
        git = [self.git, "-c", "core.fsmonitor=false"]
        refs = self.check([*git, "rev-parse", "HEAD", "HEAD^{tree}"], cwd=checkout,
                          timeout=min(8, deadline - time.monotonic()), code="SOURCE_REJECTED")
        dirty = self.check([*git, "status", "--porcelain", "--untracked-files=normal"], cwd=checkout,
                           timeout=min(8, deadline - time.monotonic()), code="SOURCE_REJECTED")
        require(refs.decode("ascii").splitlines() == [commit, tree] and not dirty.strip(), "SOURCE_REJECTED")

    def prepare_toolchain(self, began):
        observations = self.prepare_unix_toolchain(began, self.work / "target")
        require(self.remaining("toolchain", began) > 0, "TOOLCHAIN_PROBE_TIMEOUT")
        self.compiler_sha256 = observations["executablesSha256"]
        return None, observations

    def prepare_unix_toolchain(self, began, target):
        # A fresh Rustup home makes this independent of runner defaults and
        # older installations. Only the project's native pinned host is installed.
        try:
            with provenance_deadline(min(DISCOVERY_SECONDS, self.remaining("toolchain", began)),
                                     "RUSTUP_DISCOVERY_TIMEOUT"):
                discovery = discover(Path.home().resolve(strict=True))
        except RustupError as error:
            raise Rejected(error.code, error.evidence) from None
        discovery_seconds = round(time.monotonic() - began, 3)
        rustup, rustup_hash = discovery.path, discovery.digest
        steps = []
        verified = {}
        discovered = discovery.evidence() | {"rustupSha256": rustup_hash, "discoverySeconds": discovery_seconds}

        def need(condition, code):
            if not condition:
                raise Rejected(code, discovered | {"steps": steps})

        home, cargo_home = self.work / "rustup", self.work / "cargo"
        home.mkdir()
        cargo_home.mkdir()
        folders = {self.source, *self.source.parents}
        folders.update((self.worktree, *self.worktree.parents))
        for folder in folders:
            need(not any((folder / ".cargo" / name).exists(follow_symlinks=False)
                         for name in ("config.toml", "config")), "TOOLCHAIN_SELECTION_MISMATCH")
        pin = f"{VERSION}-{self.target}"
        self.env.update(RUSTUP_HOME=str(home), CARGO_HOME=str(cargo_home), RUSTUP_DIST_SERVER=DIST_SERVER,
                        RUSTUP_AUTO_INSTALL="0", RUSTUP_TOOLCHAIN=pin, RUSTUP_TERM_COLOR="never")
        def verify(stage, args, ceiling=8):
            probe_rustup = args[0] == rustup
            if probe_rustup:
                try:
                    with provenance_deadline(min(RECHECK_SECONDS, self.remaining("toolchain", began)),
                                             "RUSTUP_RECHECK_TIMEOUT"):
                        discovery.recheck()
                except RustupError as error:
                    raise Rejected(error.code, discovered | {"steps": steps, "stage": stage,
                                                              "predicate": error.predicate}) from None
                args = [sys.executable, "-I", "-B", "-c", EXECUTE_RUSTUP, *args]
            else:
                need(installed_identity(args[0]) == verified[args[0].name], "TOOLCHAIN_SELECTION_MISMATCH")
            status, raw = self.command(args, timeout=min(ceiling, self.remaining("toolchain", began)))
            steps.append({"stage": stage, "exit": status.exit, "seconds": status.seconds, "cleanup": status.cleanup,
                          "verifiedIdentityBeforeLaunch": True})
            if status.problem or status.exit != 0:
                if probe_rustup and status.exit == 126 and raw.strip() == RUSTUP_EXECVE_FAILED:
                    raise Rejected("RUSTUP_LAUNCH_FAILURE", discovered | {"steps": steps})
                prefix = "TOOLCHAIN_PROVISION_" if stage == "provision" else "TOOLCHAIN_PROBE_"
                code = status.problem if status.problem in {"TIMEOUT", "OUTPUT_LIMIT"} else (
                    "NONZERO_EXIT" if not status.problem else "CAPTURE_FAILURE")
                raise Rejected(prefix + code, discovered | {"initialInstallationState": "ABSENT", "steps": steps})
            try:
                return raw.decode("utf-8").strip()
            except UnicodeError:
                raise Rejected("RUSTUP_IDENTITY_INVALID" if stage == "rustup-version" else "TOOLCHAIN_IDENTITY_INVALID",
                               discovered | {"steps": steps}) from None

        rustup_lines = [line for line in verify("rustup-version", [rustup, "--version"]).splitlines()
                        if line.startswith("rustup ")]
        need(len(rustup_lines) == 1, "RUSTUP_IDENTITY_INVALID")
        rustup_version = rustup_lines[0]
        version_match = re.fullmatch("rustup " + VERSION_LINE, rustup_version)
        # Source tarballs lack Git data. Rustup 1.29.0's git-testament emits
        # the crate version plus the build date in that verified layout.
        if not version_match and discovery.origin.startswith("HOMEBREW"):
            version_match = BREW_DATE_VERSION.fullmatch(rustup_version)
        need(version_match, "RUSTUP_IDENTITY_INVALID")
        need(discovery.matches_version(version_match[1]), "RUSTUP_KEG_VERSION_MISMATCH")

        def installed_identity(path):
            try:
                with provenance_deadline(min(RECHECK_SECONDS, self.remaining("toolchain", began)),
                                         "TOOLCHAIN_EXECUTABLE_PROBE_TIMEOUT"):
                    return digest(path, self.target)
            except RustupError as error:
                raise Rejected(error.code, discovered | {"steps": steps, "predicate": error.predicate}) from None
            except (OSError, ValueError):
                raise Rejected("TOOLCHAIN_EXECUTABLE_REJECTED", discovered | {"steps": steps}) from None

        verify("provision", [rustup, "toolchain", "install", pin, "--profile", "minimal",
                             "--component", "clippy", "--component", "rustfmt", "--no-self-update"], 240)
        components = set(verify("components", [rustup, "component", "list", "--toolchain", pin,
                                                "--installed"]).splitlines())
        need(all(f"{component}-{self.target}" in components for component in COMPONENTS),
             "TOOLCHAIN_COMPONENT_MISSING")
        for name in ("rustc", "cargo", "rustdoc"):
            expect = home / "toolchains" / pin / "bin" / name
            need(verify("select-" + name, [rustup, "which", "--toolchain", pin, name]) == str(expect),
                 "TOOLCHAIN_SELECTION_MISMATCH")
            verified[name] = installed_identity(expect)
            if name == "cargo":
                self.cargo = expect
            elif name == "rustc":
                self.rustc = expect
            else:
                self.env["RUSTDOC"] = str(expect)
        rustdoc = verify("rustdoc-identity", [Path(self.env["RUSTDOC"]), "--version"])
        rustdoc_match = re.fullmatch("rustdoc " + VERSION_LINE, rustdoc)
        need(rustdoc_match and rustdoc_match[1] == VERSION, "RUSTDOC_IDENTITY_REJECTED")
        raw = verify("rustc-identity", [self.rustc, "-vV"]).splitlines()
        release = re.fullmatch("rustc " + VERSION_LINE, raw[0]) if raw else None
        commit = [line.removeprefix("commit-hash: ") for line in raw if line.startswith("commit-hash: ")]
        need(release and release[1] == VERSION and raw.count(f"release: {VERSION}") == 1 and
             len(commit) == 1 and SHA.fullmatch(commit[0]) and commit[0].startswith(release[2]), "TOOLCHAIN_VERSION_MISMATCH")
        need([line for line in raw if line.startswith("host: ")] == [f"host: {self.target}"], "TOOLCHAIN_HOST_MISMATCH")
        cargo = verify("cargo-identity", [self.cargo, "--version"])
        match = re.fullmatch("cargo " + VERSION_LINE, cargo)
        need(match and match[1] == VERSION, "CARGO_IDENTITY_REJECTED")
        self.env.update(RUSTC=str(self.rustc), CARGO=str(self.cargo), CARGO_TARGET_DIR=str(target),
                        RUSTC_WRAPPER="", RUSTC_WORKSPACE_WRAPPER="", CARGO_BUILD_JOBS="1", CARGO_INCREMENTAL="0",
                        CARGO_PROFILE_DEV_DEBUG="0", CARGO_PROFILE_TEST_DEBUG="0",
                        PATH=str(self.cargo.parent) + os.pathsep + self.env.get("PATH", ""))
        return discovered | {"rustdoc": rustdoc,
                "pin": pin, "host": self.target, "rustup": rustup_version, "rustupSha256": rustup_hash,
                "rustc": raw[0], "rustcCommit": commit[0], "cargo": cargo, "components": list(COMPONENTS),
                "initialInstallationState": "ABSENT", "availability": "PROVISIONED", "steps": steps,
                "executablesSha256": verified}

    def cargo_command(self, command, *, env=None):
        env = self.env if env is None else env
        rustdoc = self.cargo.with_name("rustdoc")
        require(env["RUSTC"] == str(self.rustc) and env["CARGO"] == str(self.cargo) and env["RUSTDOC"] == str(rustdoc)
                and not env["RUSTC_WRAPPER"] and not env["RUSTC_WORKSPACE_WRAPPER"],
                "TOOLCHAIN_SELECTION_MISMATCH")
        for name, path in (("rustc", self.rustc), ("cargo", self.cargo), ("rustdoc", rustdoc)):
            require(digest(path, self.target) == self.compiler_sha256[name], "TOOLCHAIN_SELECTION_MISMATCH")
        return [self.cargo, *command[1:]]

    def cleanup(self, began):
        workspace = self.workspace
        if workspace is None:
            return None, {"workspaceCreated": False}
        result = None
        evidence = {"workspaceCreated": True, "ownedWorkspaceRemoved": False, "worktreeRegistrationRemoved": None,
                    "controlRemoved": False}
        try:
            workspace.verify()
            require(self.work == workspace.root and
                    (self.worktree is None or self.worktree == workspace.root / "source"),
                    "CLEANUP_INVALID_OWNERSHIP")
            control = str(workspace.control)
            private_env = self.env | {"TEMP": control, "TMP": control, "TMPDIR": control}

            def worktree_registered():
                listing = self.check([self.git, "worktree", "list", "--porcelain", "-z"], cwd=ROOT,
                                     env=private_env, timeout=min(5, self.remaining("cleanup", began)),
                                     code="CLEANUP_WORKTREE_REMOVAL_FAILURE")
                entries = [row.split(b"\0") for row in listing.split(b"\0\0") if row.startswith(b"worktree ")]
                matching = [row[1:] for row in entries if Path(os.fsdecode(row[0][9:])) == self.worktree]
                require(not matching or matching == [[b"HEAD " + CANDIDATE.encode(), b"detached"]],
                        "CLEANUP_INVALID_OWNERSHIP")
                return bool(matching)

            registered = self.worktree is not None and worktree_registered()
            allowance = self.remaining("cleanup", began) - 18
            result, raw = self.command(
                [sys.executable, "-I", "-B", ROOT / "scripts/diagnostics/p14_d24_cleanup.py",
                 workspace.parent, workspace.anchor, json.dumps(workspace.identity), str(max(0, allowance - 2))],
                cwd=ROOT, env=private_env, capture_dir=workspace.control, timeout=allowance)
            if result.problem:
                code = {"TIMEOUT": "CLEANUP_TIMEOUT", "LAUNCH_FAILURE": "CLEANUP_LAUNCH_FAILURE"}.get(
                    result.problem, "CLEANUP_SUPERVISION_FAILURE")
                raise Rejected(code)
            try:
                detail = json.loads(raw) if len(raw) <= 4096 else {}
                code = detail.get("classification")
                number = detail.get("numericError")
                counts = detail.get("counts")
                seconds = detail.get("seconds")
                require(code in RESULTS and (number is None or type(number) is int and 0 <= number <= 65535) and
                        isinstance(counts, dict) and set(counts) <= COUNTS and
                        all(type(value) is int and 0 <= value <= 2_000_000 for value in counts.values()) and
                        type(seconds) in {int, float} and 0 <= seconds <= BUDGET["cleanup"] and
                        detail.get("ownedWorkspaceRemoved") is (code == "CLEANUP_COMPLETE") and
                        result.exit == (0 if code == "CLEANUP_COMPLETE" else 1), "CLEANUP_RESULT_REJECTED")
            except (ValueError, AttributeError, TypeError):
                raise Rejected("CLEANUP_RESULT_REJECTED") from None
            evidence.update(numericError=number, filesystemSeconds=seconds, counts=counts)
            if code != "CLEANUP_COMPLETE":
                raise Rejected(code)
            workspace.verify(remaining=True)
            require(present(self.work) is None, "CLEANUP_REMAINING_WORKSPACE")
            evidence["ownedWorkspaceRemoved"] = True
            if registered:
                self.check([self.git, "worktree", "remove", "--force", self.worktree], cwd=ROOT, env=private_env,
                           timeout=min(8, self.remaining("cleanup", began)), code="CLEANUP_WORKTREE_REMOVAL_FAILURE")
                require(not worktree_registered(), "CLEANUP_WORKTREE_REMOVAL_FAILURE")
            evidence["worktreeRegistrationRemoved"] = self.worktree is not None
            workspace.control.rmdir()
            workspace.anchor.rmdir()
            require(present(workspace.anchor) is None, "CLEANUP_REMAINING_WORKSPACE")
            evidence["controlRemoved"] = True
            return result, evidence
        except (CleanupError, Rejected, OSError) as error:
            if isinstance(error, Rejected):
                code = error.code
                evidence.update(error.evidence or {})
            else:
                code = error.code if isinstance(error, CleanupError) else "CLEANUP_FILESYSTEM_ERROR"
                number = error.number if isinstance(error, CleanupError) else getattr(error, "winerror", None) or error.errno
                evidence["numericError"] = number if type(number) is int and 0 <= number <= 65535 else None
            try:
                workspace.verify(remaining=True)
                evidence["ownedWorkspaceRemoved"] = present(self.work) is None
            except (CleanupError, OSError):
                pass
            raise Rejected(code, evidence, result=result) from None

    def execute(self, body):
        try:
            temp = Path(self.parent["RUNNER_TEMP"]).resolve(strict=True)
            self.workspace = Workspace.create(temp)
            self.work = self.workspace.root
            private_temp = self.work / "tmp"
            private_temp.mkdir()
            self.env.update(TEMP=str(private_temp), TMP=str(private_temp), TMPDIR=str(private_temp),
                            PYTHONDONTWRITEBYTECODE="1")
            self.step("source", self.verify_source)
            self.step("runner", lambda _: (None, runner_identity(self.parent)), depends=("source",))
            self.step("toolchain", self.prepare_toolchain, depends=("source", "runner"))
            body(self)
        except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.SubprocessError):
            # Missing setup evidence is retained by reconciliation, even when
            # no command can be started. Never emit an exception payload.
            if "source" not in self.rows:
                self.row("source", "FAIL", "SETUP_REJECTED")
        finally:
            for step in RECEIPTS:
                if step not in self.rows and step != "cleanup":
                    self.row(step, "BLOCKED", "NOT_REACHED")
            self.step("cleanup", self.cleanup)
        total = {state: sum(row["state"] == state for row in self.rows.values()) for state in ("PASS", "FAIL", "BLOCKED")}
        success = total["PASS"] == len(RECEIPTS)
        emit({"kind": "aggregate", "schemaVersion": 1, "lane": self.lane, "counts": total,
              "seconds": round(time.monotonic() - self.started, 3), "state": "PASS" if success else "FAIL"})
        return 0 if success else 1


def main():
    from p14_d24_checks import intel_pty

    return Lane(dict(os.environ)).execute(intel_pty)


if __name__ == "__main__":
    sys.modules["p14_d24"] = sys.modules[__name__]
    raise SystemExit(main())
