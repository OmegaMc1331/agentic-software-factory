"""Run one targeted D21 lane. All subprocess output stays private."""

from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts/v2_p14"), str(Path(__file__).resolve().parent)]
from ci_capture import MAX_LOG, capture
from ci_privacy import is_link
from package import verify_machine
from p14_d21_cleanup import COUNTS, RESULTS, CleanupError, Workspace, present
from p14_d21_intel import EXECUTE_RUSTUP, RUSTUP_EXECVE_FAILED, RustupError, discover
from p14_d21_toolchain import (
    COMPONENTS, DIST_SERVER, VERSION, VERSION_LINE, ProcessObservation,
    canonical, run_owned, tool_environment,
)

CANDIDATE = "cbc2858d100ccc7ea387432ad3c5b0f397b8af8b"
R20 = "d3298d9e0b8060d874c121609f54b60555b58a1c"
REF = "refs/heads/codex/v2-p14-d21-diagnostics"
CANDIDATE_NPM_LOCK_SHA256 = "d6896f42d45f6982da7160cd1b47df53542e47bd8e7548c99043956ce419d5d6"
REPOSITORY = "OmegaMc1331/agentic-software-factory"
REPOSITORY_ID = "1331414491"
HOSTS = {
    "windows": ("Windows", "AMD64", "windows-2025", "x86_64-pc-windows-msvc"),
    "intel": ("Darwin", "x86_64", "macos-15-intel", "x86_64-apple-darwin"),
    "audit": ("Linux", "x86_64", "ubuntu-24.04", "x86_64-unknown-linux-gnu"),
}
TOTAL = {"windows": 540, "intel": 3720, "audit": 1500}
BUDGET = {
    "source": 60, "runner": 15, "toolchain": 300,
    "cleanup-fixtures": 30, "cleanup-contracts": 240, "owned-process": 30,
    "runtime-build": 840, "runtime-inventory": 20,
    "runtime-baseline-build": 840, "runtime-baseline-inventory": 20,
    "runtime-serial": 150, "runtime-normal": 150, "pty-baseline-contended": 120,
    "pty-fresh": 90, "pty-contended": 120,
    "npm-full": 100, "npm-production": 100, "rustsec": 240, "dependency-inventory": 240, "cleanup": 120,
}
AUDIT_NPM_BUDGET = {"npm-version": 120, "npm-ci": 180, "dependency-inventory": 180}
FRESH = tuple(f"pty-fresh-{index}" for index in range(1, 6))
CONTENDED = tuple(f"pty-contended-{index}" for index in range(1, 6))
COMMON = ("source", "runner", "toolchain")
RECEIPTS = {
    "windows": ("source", "runner", "cleanup-fixtures", "cleanup-contracts", "owned-process", "cleanup"),
    "intel": (*COMMON, "runtime-baseline-build", "runtime-baseline-inventory", "runtime-build", "runtime-inventory",
              "runtime-serial", "runtime-normal", "pty-baseline-contended", *FRESH, *CONTENDED, "cleanup"),
    "audit": (*COMMON, "npm-version", "npm-ci", "npm-full", "npm-production", "rustsec", "dependency-inventory",
              "cleanup"),
}
SHA = re.compile(r"[a-f0-9]{40}")
PORTABLE = re.compile(r"[a-zA-Z0-9_.-]{1,60}")
LOCK = "apps/dashboard/package-lock.json"


class Rejected(ValueError):
    def __init__(self, code, evidence=None, *, result=None):
        self.code, self.evidence, self.result = code, evidence, result


def require(condition, code="EVIDENCE_REJECTED"):
    if not condition:
        raise Rejected(code)


def stage_budget(lane, step):
    if lane == "audit" and step in AUDIT_NPM_BUDGET:
        return AUDIT_NPM_BUDGET[step]
    return BUDGET[step.rsplit("-", 1)[0] if step in FRESH + CONTENDED else step]


def emit(value):
    print(json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False), flush=True)


def windows_identity(env, edition, build, revision):
    require(re.fullmatch(r"Server(Datacenter|Standard)(Eval)?", edition or ""), "RUNNER_EDITION_REJECTED")
    require(re.fullmatch(r"[0-9]{4,6}", build or "") and int(build) >= 26100 and
            type(revision) is int and 0 <= revision <= 999999, "RUNNER_BUILD_REJECTED")
    image, version, agent = (env.get(key, "") for key in ("IMAGEOS", "IMAGEVERSION", "RUNNER_VERSION"))
    require(bool(image), "RUNNER_IMAGE_MISSING")
    require(re.fullmatch(r"(win25|win2025|windows-2025)(-vs20[0-9]{2})?", image), "RUNNER_IMAGE_INVALID")
    require(bool(version), "RUNNER_REVISION_MISSING")
    require(re.fullmatch(r"[0-9]{8}\.[0-9]{1,6}\.[0-9]{1,6}", version), "RUNNER_REVISION_INVALID")
    require(not agent or re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,4}){2}", agent), "RUNNER_VERSION_INVALID")
    require(bool(env.get("SYSTEMROOT")), "SYSTEM_ROOT_MISSING")
    try:
        canonical(Path(env["SYSTEMROOT"]), directory=True)
    except (OSError, ValueError):
        raise Rejected("SYSTEM_ROOT_REJECTED") from None
    return {"edition": edition, "build": f"{build}.{revision}", "image": image, "revision": version,
            "runnerVersion": agent or None}


def runner_identity(lane, env):
    system, arch, label, _ = HOSTS[lane]
    require((platform.system(), platform.machine()) == (system, arch) and
            env.get("RUNNER_ENVIRONMENT") == "github-hosted", "RUNNER_PLATFORM_REJECTED")
    if lane == "windows":
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as key:
            edition, build, revision = (winreg.QueryValueEx(key, item)[0] for item in
                                        ("EditionID", "CurrentBuildNumber", "UBR"))
        detail = windows_identity(env, edition, build, revision)
    else:
        version = platform.mac_ver()[0] if lane == "intel" else platform.freedesktop_os_release().get("VERSION_ID")
        require(re.fullmatch(r"15(?:\.[0-9]{1,3}){1,2}" if lane == "intel" else r"24\.04", version or ""),
                "RUNNER_BUILD_REJECTED")
        detail = {"osVersion": version}
        for key in ("ImageOS", "ImageVersion", "RUNNER_VERSION"):
            if env.get(key) and PORTABLE.fullmatch(env[key]):
                detail[key] = env[key]
    return detail | {"label": label, "architecture": arch, "python": platform.python_version()}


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
    def __init__(self, lane, parent):
        self.lane = lane
        self.parent = parent
        self.env = {key: value for key, value in tool_environment(parent).items()
                    if not key.upper().startswith(("GIT_CONFIG", "PYTHON")) and
                    key.upper() not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                                        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE"}}
        self.source = ROOT
        self.work = None
        self.worktree = None
        self.workspace = None
        self.sentinel = None
        self.rows = {}
        self.started = time.monotonic()
        self.deadline = self.started + TOTAL[lane]
        self.target = HOSTS[lane][3]
        self.git = shutil.which("git.exe" if os.name == "nt" else "git")

    def remaining(self, step, since):
        return max(0, min(stage_budget(self.lane, step) - (time.monotonic() - since),
                          self.deadline - time.monotonic() - (125 if step != "cleanup" else 0)))

    def command(self, args, *, cwd=None, timeout, env=None, progress=None, capture_dir=None):
        if timeout <= 0:
            return ProcessObservation(None, 0.0, "TIMEOUT", "NO_PROCESS"), b""
        environment = self.env if env is None else env
        if os.name == "nt":
            return run_owned(args, cwd=cwd or self.source, environment=environment, timeout=timeout,
                             limit=MAX_LOG, progress=progress)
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
        require(step in RECEIPTS[self.lane] and step not in self.rows)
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
        require(hashes[:3] == [head, CANDIDATE, R20] and len(hashes) == 5 and all(SHA.fullmatch(h) for h in hashes[3:]),
                "SOURCE_REJECTED")
        self.verify_checkout(ROOT, head, hashes[4], self.remaining("source", began))
        self.worktree = self.work / "source"
        self.check([self.git, "-c", "core.autocrlf=false", "worktree", "add", "--detach",
                    str(self.worktree), CANDIDATE], cwd=ROOT, timeout=self.remaining("source", began), code="SOURCE_REJECTED")
        self.verify_checkout(self.worktree, CANDIDATE, hashes[3], self.remaining("source", began))
        if self.lane == "intel":
            changed = self.check([self.git, "diff", "--no-renames", "--name-only", CANDIDATE, head, "--", "crates"],
                                 cwd=ROOT, timeout=min(8, self.remaining("source", began))).decode("ascii").splitlines()
            require(changed == ["crates/factory-runtime/src/lib.rs", "crates/factory-runtime/src/pty_diagnostics.rs"],
                    "SOURCE_REJECTED")
        else:
            self.source = self.worktree
        cargo_lock = (self.worktree / "Cargo.lock").read_bytes()
        for checkout in {self.source, self.worktree}:
            pin = tomllib.loads((checkout / "rust-toolchain.toml").read_text(encoding="utf-8"))["toolchain"]
            require(pin == {"channel": VERSION, "profile": "minimal", "components": ["clippy", "rustfmt"]} and
                    sha256((checkout / LOCK).read_bytes()).hexdigest() == CANDIDATE_NPM_LOCK_SHA256 and
                    (checkout / "Cargo.lock").read_bytes() == cargo_lock, "SOURCE_PIN_REJECTED")
        return None, {"candidate": CANDIDATE, "candidateTree": hashes[3], "diagnostic": head,
                      "diagnosticTree": hashes[4],
                      "executedSource": head if self.lane == "intel" else CANDIDATE,
                      **({"runtimeSources": {"baseline": CANDIDATE, "instrumented": head}} if self.lane == "intel" else {}),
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
        discovery = None
        if self.lane == "intel":
            try:
                discovery = discover(Path.home().resolve())
            except RustupError as error:
                raise Rejected(error.code, {"homeState": error.home_state}) from None
            rustup, rustup_hash = discovery.path, discovery.digest
        else:
            rustup = Path.home().resolve() / ".cargo/bin/rustup"
            try:
                rustup_hash = digest(rustup, self.target)
            except (OSError, ValueError):
                raise Rejected("RUSTUP_UNAVAILABLE") from None
        home, cargo_home = self.work / "rustup", self.work / "cargo"
        home.mkdir()
        cargo_home.mkdir()
        folders = {self.source, *self.source.parents}
        if self.lane == "intel":
            folders.update((self.worktree, *self.worktree.parents))
        for folder in folders:
            require(not any((folder / ".cargo" / name).exists(follow_symlinks=False)
                            for name in ("config.toml", "config")), "TOOLCHAIN_SELECTION_MISMATCH")
        pin = f"{VERSION}-{self.target}"
        self.env.update(RUSTUP_HOME=str(home), CARGO_HOME=str(cargo_home), RUSTUP_DIST_SERVER=DIST_SERVER,
                        RUSTUP_AUTO_INSTALL="0", RUSTUP_TOOLCHAIN=pin, RUSTUP_TERM_COLOR="never")
        steps = []
        discovered = ({"rustupOrigin": discovery.origin, "rustupExecutableFormat": discovery.format,
                       "homeState": discovery.home_state, "rustupSha256": discovery.digest} if discovery else {})

        def verify(stage, args, ceiling=8):
            probe_rustup = discovery and args[0] == rustup
            if probe_rustup:
                try:
                    discovery.recheck()
                except RustupError as error:
                    raise Rejected(error.code, discovered | {"steps": steps}) from None
                args = [sys.executable, "-I", "-B", "-c", EXECUTE_RUSTUP, *args]
            status, raw = self.command(args, timeout=min(ceiling, self.remaining("toolchain", began)))
            steps.append({"stage": stage, "exit": status.exit, "seconds": status.seconds, "cleanup": status.cleanup})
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

        rustup_lines = verify("rustup-version", [rustup, "--version"]).splitlines()
        rustup_version = rustup_lines[0] if rustup_lines else ""
        version_match = re.fullmatch("rustup " + VERSION_LINE, rustup_version)
        if not version_match or discovery and not discovery.matches_version(version_match[1]):
            raise Rejected("RUSTUP_IDENTITY_INVALID", discovered | {"steps": steps})
        verify("provision", [rustup, "toolchain", "install", pin, "--profile", "minimal",
                             "--component", "clippy", "--component", "rustfmt", "--no-self-update"], 240)
        components = set(verify("components", [rustup, "component", "list", "--toolchain", pin,
                                                "--installed"]).splitlines())
        require(all(f"{component}-{self.target}" in components for component in COMPONENTS),
                "TOOLCHAIN_COMPONENT_MISSING")
        verified = {}
        for name in ("rustc", "cargo", "rustdoc"):
            expect = home / "toolchains" / pin / "bin" / name
            require(verify("select-" + name, [rustup, "which", "--toolchain", pin, name]) == str(expect),
                    "TOOLCHAIN_SELECTION_MISMATCH")
            verified[name] = digest(expect, self.target)
            if name == "cargo":
                self.cargo = expect
            elif name == "rustc":
                self.rustc = expect
            else:
                self.env["RUSTDOC"] = str(expect)
        if discovery:
            rustdoc = verify("rustdoc-identity", [Path(self.env["RUSTDOC"]), "--version"])
            rustdoc_match = re.fullmatch("rustdoc " + VERSION_LINE, rustdoc)
            require(rustdoc_match and rustdoc_match[1] == VERSION, "RUSTDOC_IDENTITY_REJECTED")
        raw = verify("rustc-identity", [self.rustc, "-vV"]).splitlines()
        release = re.fullmatch("rustc " + VERSION_LINE, raw[0]) if raw else None
        commit = [line.removeprefix("commit-hash: ") for line in raw if line.startswith("commit-hash: ")]
        require(release and release[1] == VERSION and raw.count(f"release: {VERSION}") == 1 and
                len(commit) == 1 and SHA.fullmatch(commit[0]) and commit[0].startswith(release[2]), "TOOLCHAIN_VERSION_MISMATCH")
        require([line for line in raw if line.startswith("host: ")] == [f"host: {self.target}"],
                "TOOLCHAIN_HOST_MISMATCH")
        cargo = verify("cargo-identity", [self.cargo, "--version"])
        match = re.fullmatch("cargo " + VERSION_LINE, cargo)
        require(match and match[1] == VERSION, "CARGO_IDENTITY_REJECTED")
        self.env.update(RUSTC=str(self.rustc), CARGO=str(self.cargo), CARGO_TARGET_DIR=str(target),
                        RUSTC_WRAPPER="", RUSTC_WORKSPACE_WRAPPER="", CARGO_BUILD_JOBS="1", CARGO_INCREMENTAL="0",
                        CARGO_PROFILE_DEV_DEBUG="0", CARGO_PROFILE_TEST_DEBUG="0",
                        PATH=str(self.cargo.parent) + os.pathsep + self.env.get("PATH", ""))
        return discovered | ({"rustdoc": rustdoc} if discovery else {}) | {
                "pin": pin, "host": self.target, "rustup": rustup_version, "rustupSha256": rustup_hash,
                "rustc": raw[0], "rustcCommit": commit[0], "cargo": cargo, "components": list(COMPONENTS),
                "initialInstallationState": "ABSENT", "availability": "PROVISIONED", "steps": steps,
                "executablesSha256": verified}

    def cargo_command(self, command, *, env=None):
        env = self.env if env is None else env
        require(env["RUSTC"] == str(self.rustc) and env["CARGO"] == str(self.cargo) and
                not env["RUSTC_WRAPPER"] and not env["RUSTC_WORKSPACE_WRAPPER"],
                "TOOLCHAIN_SELECTION_MISMATCH")
        for name, path in (("rustc", self.rustc), ("cargo", self.cargo)):
            require(digest(path, self.target) == self.compiler_sha256[name], "TOOLCHAIN_SELECTION_MISMATCH")
        return [self.cargo, *command[1:]]

    def npm_bootstrap(self, began):
        node = Path(shutil.which("node.exe" if os.name == "nt" else "node") or ".").resolve(strict=True)
        require(node.is_file(), "NODE_UNAVAILABLE")
        node_version = self.check([node, "--version"], timeout=10).decode("ascii").strip()
        require(node_version == "v" + (self.source / ".node-version").read_text().strip().removeprefix("v"),
                "NODE_IDENTITY_REJECTED")
        bundled = node.parent / "node_modules/npm/bin/npm-cli.js" if os.name == "nt" else (
            node.parent.parent / "lib/node_modules/npm/bin/npm-cli.js")
        if os.name == "nt" and not bundled.is_file():
            bundled = node.parent.parent / "node_modules/npm/bin/npm-cli.js"
        require(bundled.is_file(), "NPM_BOOTSTRAP_UNAVAILABLE")
        self.npm_env = {key: value for key, value in self.env.items() if not key.upper().startswith("NPM_CONFIG_")
                        and key.upper() not in ("NPM_TOKEN", "NODE_OPTIONS")}
        prefix = self.work / "npm"
        prefix.mkdir()
        for file in ("npm-user", "npm-global"):
            (prefix / file).touch()
        self.npm_env.update(NPM_CONFIG_REGISTRY="https://registry.npmjs.org/", NPM_CONFIG_CACHE=str(prefix / "cache"),
                            NPM_CONFIG_USERCONFIG=str(prefix / "npm-user"), NPM_CONFIG_GLOBALCONFIG=str(prefix / "npm-global"))
        self.check([node, bundled, "install", "--prefix", prefix, "--ignore-scripts", "--no-fund", "--no-audit",
                    "npm@12.0.2"], timeout=self.remaining("npm-version", began) - 10, env=self.npm_env)
        self.npm = [node, prefix / "node_modules/npm/bin/npm-cli.js"]
        version = self.check([*self.npm, "--version"], timeout=10, env=self.npm_env).decode("ascii").strip()
        require(version == "12.0.2", "NPM_IDENTITY_REJECTED")
        return None, {"node": node_version, "npm": version}

    def npm_command(self, step, began, args):
        return self.command([*self.npm, *args], cwd=self.source / "apps/dashboard",
                            timeout=self.remaining(step, began), env=self.npm_env)

    def npm_install(self, began):
        result, _ = self.npm_command("npm-ci", began, ["ci", "--no-audit", "--no-fund"])
        if result.problem or result.exit != 0:
            return result, None
        selected = {}
        dashboard = self.source / "apps/dashboard"
        require(sha256((dashboard / "package-lock.json").read_bytes()).hexdigest() == CANDIDATE_NPM_LOCK_SHA256,
                "LOCK_CHANGED")
        for package, version in (("cross-spawn", "7.1.1"), ("ws", "8.23.0"), ("picomatch", "4.0.5")):
            manifest = json.loads((dashboard / "node_modules" / package / "package.json").read_bytes())
            require((manifest["name"], manifest["version"]) == (package, version), "INSTALL_GRAPH_REJECTED")
            selected[package] = version
        return result, selected

    def cleanup(self, began):
        workspace = self.workspace
        if workspace is None:
            return None, {"workspaceCreated": False}
        result = None
        evidence = {"workspaceCreated": True, "ownedWorkspaceRemoved": False, "worktreeRegistrationRemoved": None,
                    "externalSentinelPreserved": None, "controlRemoved": False}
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
                [sys.executable, "-I", "-B", ROOT / "scripts/diagnostics/p14_d21_cleanup.py",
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
            if self.sentinel:
                sentinel = workspace.control / "external-sentinel"
                info = present(sentinel)
                require(info and not is_link(info) and sentinel.is_file() and
                        (info.st_dev, info.st_ino, info.st_size) == self.sentinel[0] and
                        sha256(sentinel.read_bytes()).hexdigest() == self.sentinel[1], "CLEANUP_SENTINEL_CHANGED")
                evidence["externalSentinelPreserved"] = True
                sentinel.unlink()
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
            self.step("runner", lambda _: (None, runner_identity(self.lane, self.parent)), depends=("source",))
            if self.lane != "windows":
                self.step("toolchain", self.prepare_toolchain, depends=("source", "runner"))
            body(self)
        except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.SubprocessError):
            # Missing setup evidence is retained by reconciliation, even when
            # no command can be started. Never emit an exception payload.
            if "source" not in self.rows:
                self.row("source", "FAIL", "SETUP_REJECTED")
        finally:
            for step in RECEIPTS[self.lane]:
                if step not in self.rows and step != "cleanup":
                    self.row(step, "BLOCKED", "NOT_REACHED")
            self.step("cleanup", self.cleanup)
        total = {state: sum(row["state"] == state for row in self.rows.values()) for state in ("PASS", "FAIL", "BLOCKED")}
        success = total["PASS"] == len(RECEIPTS[self.lane])
        emit({"kind": "aggregate", "schemaVersion": 1, "lane": self.lane, "counts": total,
              "seconds": round(time.monotonic() - self.started, 3), "state": "PASS" if success else "FAIL"})
        return 0 if success else 1


def main():
    from p14_d21_checks import dependency_audit, intel_pty, windows_cleanup

    lanes = {"windows": windows_cleanup, "intel": intel_pty, "audit": dependency_audit}
    lane = sys.argv[1]
    return Lane(lane, dict(os.environ)).execute(lanes[lane])


if __name__ == "__main__":
    # Use one module identity for imported receipt constants and the launcher.
    sys.modules["p14_d21"] = sys.modules[__name__]
    raise SystemExit(main())
