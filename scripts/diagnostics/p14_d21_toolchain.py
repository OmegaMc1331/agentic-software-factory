"""Prepare and bind the frozen native toolchain inside the Windows diagnostic."""

from contextlib import ExitStack
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from enum import StrEnum
from hashlib import file_digest
import os
from pathlib import Path
import re
import struct
import subprocess
import time

from ci_capture import WindowsJob, child_environment
from ci_privacy import is_link


VERSION = "1.99.1"
HOST = "x86_64-pc-windows-msvc"
PIN = f"{VERSION}-{HOST}"
COMPONENTS = ("cargo", "clippy", "rust-std", "rustc", "rustfmt")
COMPILERS = ("rustc", "cargo")
INSTALLATION_MEMBERS = (*COMPILERS, "cargo-clippy", "clippy-driver", "cargo-fmt", "rustfmt")
DIST_SERVER = "https://static.rust-lang.org"
PREPARE_SECONDS = 300
INSTALL_SECONDS = 240
PROBE_SECONDS = 8
CLEANUP_SECONDS = 5
OUTPUT_LIMIT = 256 << 10
CREATE_SUSPENDED = 0x00000004


class InstallationState(StrEnum):
    ABSENT = "ABSENT"
    PRESENT_INCOMPLETE = "PRESENT_INCOMPLETE"
    PRESENT_COMPLETE = "PRESENT_COMPLETE"
    PRESENT_INVALID = "PRESENT_INVALID"


class ToolchainFailure(ValueError):
    def __init__(self, classification):
        super().__init__(classification)
        self.classification = classification
        self.evidence = None


@dataclass(frozen=True)
class ProcessObservation:
    exit: int | None
    seconds: float
    problem: str | None
    cleanup: str


class JobAccounting(ctypes.Structure):
    _fields_ = [
        ("total_user", ctypes.c_int64), ("total_kernel", ctypes.c_int64),
        ("period_user", ctypes.c_int64), ("period_kernel", ctypes.c_int64),
        ("faults", wintypes.DWORD), ("total", wintypes.DWORD),
        ("active", wintypes.DWORD), ("terminated", wintypes.DWORD),
    ]


def stopped_tree(winapi, job, process, attached):
    deadline = time.monotonic() + CLEANUP_SECONDS
    if attached:
        terminate = job.kernel.TerminateJobObject
        terminate.argtypes = (wintypes.HANDLE, wintypes.UINT)
        terminate.restype = wintypes.BOOL
        query = job.kernel.QueryInformationJobObject
        query.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p)
        query.restype = wintypes.BOOL
        if not terminate(job.handle, 1):
            return False
        accounting = JobAccounting()
        while True:
            if not query(job.handle, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None):
                return False
            if accounting.active == 0:
                break
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)
    elif winapi.WaitForSingleObject(process, 0) != winapi.WAIT_OBJECT_0:
        winapi.TerminateProcess(process, 1)
    return winapi.WaitForSingleObject(process, max(0, int((deadline - time.monotonic()) * 1000))) == winapi.WAIT_OBJECT_0


def read_output(winapi, process, reader, output, deadline, limit, progress=None):
    next_sample = time.monotonic()
    while time.monotonic() < deadline:
        if progress and time.monotonic() >= next_sample:
            if not progress(output):
                return None, "RESOURCE_LIMIT"
            next_sample = time.monotonic() + 1
        try:
            available, _ = winapi.PeekNamedPipe(reader, 0)
        except OSError as error:
            if error.winerror not in (109, 232):
                raise
            available = 0
        if available:
            if available > limit - len(output):
                return None, "OUTPUT_LIMIT"
            chunk, error = winapi.ReadFile(reader, min(available, 65536))
            if error or not chunk:
                return None, "OUTPUT_ERROR"
            output.extend(chunk)
        elif winapi.WaitForSingleObject(process, 0) == winapi.WAIT_OBJECT_0:
            return winapi.GetExitCodeProcess(process), None
        else:
            time.sleep(0.01)
    return None, "TIMEOUT"


def run_owned(argv, *, cwd, environment, timeout, limit=OUTPUT_LIMIT, progress=None):
    """Contain a suspended child before it can create descendants. Capture bytes privately."""
    import _winapi as winapi
    import msvcrt

    start = time.monotonic()
    deadline = start + timeout
    observed_exit = None
    problem = None
    cleanup = "NO_PROCESS"
    output = bytearray()
    with ExitStack() as stack:
        process = None
        attached = False
        running = False
        try:
            job = WindowsJob()
            stack.callback(job.close)
            reader, writer = winapi.CreatePipe(None, 0)
            stack.callback(winapi.CloseHandle, reader)
            try:
                with open(os.devnull, "rb") as null:
                    empty_input = msvcrt.get_osfhandle(null.fileno())
                    os.set_handle_inheritable(empty_input, True)
                    os.set_handle_inheritable(writer, True)
                    startup = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESTDHANDLES, hStdInput=empty_input,
                                                     hStdOutput=writer, hStdError=writer, lpAttributeList={
                                                         "handle_list": [empty_input, writer],
                                                     })
                    args = list(map(str, argv))
                    process, thread, _, _ = winapi.CreateProcess(
                        args[0], subprocess.list2cmdline(args), None, None, True,
                        subprocess.CREATE_NO_WINDOW | CREATE_SUSPENDED, child_environment(environment), str(cwd), startup,
                    )
                    stack.callback(winapi.CloseHandle, process)
                    stack.callback(winapi.CloseHandle, thread)
            finally:
                winapi.CloseHandle(writer)

            attached = bool(job.kernel.AssignProcessToJobObject(job.handle, process))
            resume = job.kernel.ResumeThread
            resume.argtypes = (wintypes.HANDLE,)
            resume.restype = wintypes.DWORD
            if not attached or resume(thread) != 1:
                raise OSError("Owned startup failed")
            running = True
            observed_exit, problem = read_output(winapi, process, reader, output, deadline, limit, progress)
        except (OSError, ValueError, subprocess.SubprocessError):
            problem = "OUTPUT_ERROR" if running else "LAUNCH_FAILURE"
        finally:
            if process is not None:
                try:
                    stopped = stopped_tree(winapi, job, process, attached)
                except OSError:
                    stopped = False
                cleanup = ("TREE_REAPED" if attached else "SUSPENDED_PROCESS_REAPED") if stopped else "UNVERIFIED"
        if cleanup == "UNVERIFIED":
            problem = "CLEANUP_FAILURE"
    return ProcessObservation(observed_exit, round(time.monotonic() - start, 3), problem, cleanup), bytes(output)


def tool_environment(parent):
    # Cargo can use environment settings even with an explicit compiler path.
    # Keep the existing runner-channel exclusions and discard inherited toolchain choices.
    network_overrides = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE",
                         "SSL_CERT_DIR", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE"}
    return {key: value for key, value in child_environment(parent).items()
            if not key.upper().startswith(("RUST", "CARGO")) and key.upper() not in network_overrides}


def canonical(path, *, directory=False):
    if not path.is_absolute() or re.fullmatch(r"[a-zA-Z]:", path.drive) is None or ".." in path.parts:
        raise ValueError("Unapproved toolchain path")
    for folder in reversed(path.parents):
        if is_link(folder.lstat()) or not folder.is_dir():
            raise ValueError("Unapproved toolchain ancestor")
    if is_link(path.lstat()) or path.resolve(strict=True) != path or (path.is_dir() if directory else path.is_file()) is not True:
        raise ValueError("Unapproved toolchain object")
    return path


def binary_identity(path):
    canonical(path)
    if not 64 <= path.stat().st_size <= 256 << 20:
        raise ValueError("Invalid native toolchain file size")
    with path.open("rb") as binary:
        dos = binary.read(64)
        if len(dos) != 64:
            raise ValueError("Invalid native toolchain image")
        offset, = struct.unpack_from("<I", dos, 60)
        if dos[:2] != b"MZ" or not 64 <= offset <= 65536:
            raise ValueError("Invalid native toolchain image")
        binary.seek(offset)
        if binary.read(6) != b"PE\0\0\x64\x86":
            raise ValueError("Invalid native toolchain architecture")
        binary.seek(0)
        return file_digest(binary, "sha256").hexdigest()


VERSION_LINE = r"([0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}) \(([a-f0-9]{9}) ([0-9]{4}-[0-9]{2}-[0-9]{2})\)"


def rustc_identity(raw):
    parts = raw.decode("ascii").splitlines()
    line = re.fullmatch("rustc " + VERSION_LINE, parts[0]) if parts else None
    entries = [part.split(": ", 1) for part in parts[1:]]
    if line is None or any(len(entry) != 2 for entry in entries):
        raise ToolchainFailure("TOOLCHAIN_OUTPUT_INVALID")
    info = dict(entries)
    if (len(info) != len(entries) or set(info) != {"binary", "commit-hash", "commit-date", "host", "release", "LLVM version"}
            or info["binary"] != "rustc" or not re.fullmatch(r"[a-f0-9]{40}", info["commit-hash"])
            or not info["commit-hash"].startswith(line[2]) or info["commit-date"] != line[3]
            or info["release"] != line[1] or not re.fullmatch(r"[a-z0-9_]+(?:-[a-z0-9_]+){2,4}", info["host"])
            or not re.fullmatch(r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}", info["LLVM version"])):
        raise ToolchainFailure("TOOLCHAIN_OUTPUT_INVALID")
    if line[1] != VERSION:
        raise ToolchainFailure("TOOLCHAIN_VERSION_MISMATCH")
    if info["host"] != HOST:
        raise ToolchainFailure("TOOLCHAIN_HOST_MISMATCH")
    return parts[0], info["commit-hash"]


class Toolchain:
    def __init__(self, work, environment):
        self.work = work
        self.env = tool_environment(environment)
        self.steps = []
        self.executables = {}
        self.hashes = {}
        self.started = None
        self.deadline = None
        self.initial_installation = None

    def observe(self, stage, argv, *, install=False):
        ceiling = INSTALL_SECONDS if install else PROBE_SECONDS
        remaining = self.deadline - time.monotonic() - CLEANUP_SECONDS
        prefix = "TOOLCHAIN_PROVISION" if install else "TOOLCHAIN_PROBE"
        if remaining <= 0:
            raise ToolchainFailure(prefix + "_TIMEOUT")
        capture_env = {key: value for key, value in self.env.items() if key.upper() not in {"TEMP", "TMP", "TMPDIR"}}
        capture_env.update(TEMP=str(self.work), TMP=str(self.work), TMPDIR=str(self.work))
        status, raw = run_owned(argv, cwd=self.work, environment=capture_env, timeout=min(remaining, ceiling))
        self.steps.append({"stage": stage, "exit": status.exit, "seconds": status.seconds,
                           "problem": status.problem, "cleanup": status.cleanup})
        if status.problem == "CLEANUP_FAILURE":
            raise ToolchainFailure("TOOLCHAIN_CLEANUP_FAILURE")
        if status.problem in {"TIMEOUT", "LAUNCH_FAILURE"}:
            raise ToolchainFailure(prefix + "_" + status.problem)
        if status.problem or status.exit is None:
            raise ToolchainFailure("TOOLCHAIN_OUTPUT_INVALID")
        if status.exit != 0:
            raise ToolchainFailure(prefix + "_NONZERO_EXIT")
        if status.cleanup != "TREE_REAPED":
            raise ToolchainFailure("TOOLCHAIN_CLEANUP_FAILURE")
        return raw

    def prepare(self, remaining, source, target):
        self.started = time.monotonic()
        self.deadline = self.started + min(PREPARE_SECONDS, remaining)
        try:
            result = self._prepare()
            self.env = self.build_environment(source, target)
            if time.monotonic() > self.deadline:
                raise ToolchainFailure("TOOLCHAIN_PROBE_TIMEOUT")
            return result | self.observations()
        except (OSError, ValueError) as error:
            failure = error if isinstance(error, ToolchainFailure) else ToolchainFailure("TOOLCHAIN_OUTPUT_INVALID")
            failure.evidence = self.observations()
            raise failure from None

    def observations(self):
        result = {"elapsedSeconds": round(time.monotonic() - self.started, 3), "steps": self.steps[:]}
        if self.initial_installation is not None:
            result["initialInstallationState"] = self.initial_installation.value
        return result

    def _prepare(self):
        try:
            profile = canonical(Path(self.env["USERPROFILE"]), directory=True)
            rustup = profile / ".cargo" / "bin" / "rustup.exe"
            rustup_hash = binary_identity(rustup)
        except (KeyError, OSError, ValueError):
            raise ToolchainFailure("RUSTUP_UNAVAILABLE") from None

        fresh_home = self.work / "rustup"
        cargo_home = self.work / "cargo"
        fresh_home.mkdir()
        cargo_home.mkdir()
        self.env.update(RUSTUP_HOME=str(fresh_home), CARGO_HOME=str(cargo_home),
                        RUSTUP_DIST_SERVER=DIST_SERVER, RUSTUP_AUTO_INSTALL="0", RUSTUP_TERM_COLOR="never")
        rustup_raw = self.observe("rustup-version", [rustup, "--version"])
        lines = rustup_raw.decode("ascii").splitlines()
        version = next((line for line in lines if re.fullmatch("rustup " + VERSION_LINE, line)), None)
        if version is None or sum(line.startswith("rustup ") for line in lines) != 1:
            raise ToolchainFailure("RUSTUP_UNAVAILABLE")

        home = profile / ".rustup"
        try:
            state, inspected = self.inspect_installation(rustup, home)
        except (OSError, ValueError):
            self.initial_installation = InstallationState.PRESENT_INVALID
            raise
        self.initial_installation = state
        reuse = state == InstallationState.PRESENT_COMPLETE
        if state in (InstallationState.ABSENT, InstallationState.PRESENT_INCOMPLETE):
            home = fresh_home
            self.env["RUSTUP_HOME"] = str(home)
            self.observe("provision", [rustup, "toolchain", "install", PIN, "--profile", "minimal", "--component",
                                       "clippy", "--component", "rustfmt", "--no-self-update"], install=True)
            selected_state, inspected = self.inspect_installation(rustup, home)
            if selected_state == InstallationState.ABSENT:
                raise ToolchainFailure("TOOLCHAIN_NOT_INSTALLED")
            if selected_state == InstallationState.PRESENT_INCOMPLETE:
                raise ToolchainFailure("TOOLCHAIN_COMPONENT_MISSING")
            if selected_state != InstallationState.PRESENT_COMPLETE:
                raise ToolchainFailure("TOOLCHAIN_SELECTION_MISMATCH")
        elif not reuse:
            raise ToolchainFailure("TOOLCHAIN_SELECTION_MISMATCH")
        try:
            rustc, commit, cargo = self.verify_installation(rustup, home, inspected)
        except (OSError, ValueError):
            if reuse:
                self.initial_installation = InstallationState.PRESENT_INVALID
            raise
        return {"pin": PIN, "host": HOST, "availability": "PREINSTALLED" if reuse else "PROVISIONED",
                "components": list(COMPONENTS), "rustup": version, "rustupSha256": rustup_hash, "rustc": rustc,
                "rustcCommit": commit, "cargo": cargo, "executablesSha256": self.hashes.copy()}

    def inspect_installation(self, rustup, home):
        installed = home / "toolchains" / PIN
        try:
            canonical(installed, directory=True)
        except FileNotFoundError:
            return InstallationState.ABSENT, {}
        except (OSError, ValueError):
            raise ToolchainFailure("TOOLCHAIN_SELECTION_MISMATCH") from None

        # A missing member can justify a disposable install. Check every
        # present member so a missing file cannot mask invalid provenance.
        inspected = {}
        for name in INSTALLATION_MEMBERS:
            try:
                inspected[name] = binary_identity(installed / "bin" / (name + ".exe"))
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                raise ToolchainFailure("TOOLCHAIN_SELECTION_MISMATCH") from None
        if len(inspected) != len(INSTALLATION_MEMBERS):
            return InstallationState.PRESENT_INCOMPLETE, inspected

        self.env["RUSTUP_HOME"] = str(home)
        components = self.observe("components", [rustup, "component", "list", "--toolchain", PIN, "--installed"])
        installed_components = components.decode("ascii").splitlines()
        if len(installed_components) > 512 or any(not re.fullmatch("[a-z0-9_-]{1,96}", name) for name in installed_components):
            raise ToolchainFailure("TOOLCHAIN_OUTPUT_INVALID")
        if not all(f"{name}-{HOST}" in installed_components for name in COMPONENTS):
            return InstallationState.PRESENT_INCOMPLETE, inspected
        return InstallationState.PRESENT_COMPLETE, inspected

    def verify_installation(self, rustup, home, inspected):
        for name in COMPILERS:
            path = home / "toolchains" / PIN / "bin" / (name + ".exe")
            output = self.observe("select-" + name, [rustup, "which", "--toolchain", PIN, name])
            try:
                observed = output.decode("utf-8").splitlines()
                if len(observed) != 1 or canonical(Path(observed[0])) != path or binary_identity(path) != inspected[name]:
                    raise ValueError("Unexpected Rustup selection")
            except (OSError, ValueError):
                raise ToolchainFailure("TOOLCHAIN_SELECTION_MISMATCH") from None
            self.hashes[name] = inspected[name]
            self.executables[name] = path
        self.env["RUSTUP_TOOLCHAIN"] = PIN
        rustc, commit = rustc_identity(self.observe("rustc-identity", [self.command("rustc"), "-vV"]))
        cargo = self.observe("cargo-identity", [self.command("cargo"), "--version"]).decode("ascii").strip()
        cargo_match = re.fullmatch("cargo " + VERSION_LINE, cargo)
        if cargo_match is None or cargo_match[1] != VERSION:
            raise ToolchainFailure("CARGO_IDENTITY_REJECTED")
        return rustc, commit, cargo

    def command(self, name):
        try:
            path = self.executables[name]
            if binary_identity(path) != self.hashes[name]:
                raise ValueError("Toolchain executable digest changed")
        except (KeyError, OSError, ValueError):
            raise ToolchainFailure("TOOLCHAIN_SELECTION_MISMATCH") from None
        return path

    def build_environment(self, source, target):
        try:
            # Cargo looks for config in its current directory and each parent.
            # The frozen candidate has no Cargo config and the fresh CARGO_HOME starts empty.
            cargo_home = Path(self.env["CARGO_HOME"])
            for config in (cargo_home, *(root / ".cargo" for root in (source, *source.parents))):
                if any((config / file).exists(follow_symlinks=False) for file in ("config", "config.toml")):
                    raise ValueError("Unexpected Cargo config")
        except (OSError, ValueError):
            raise ToolchainFailure("TOOLCHAIN_SELECTION_MISMATCH") from None
        rustc = self.command("rustc")
        cargo = self.command("cargo")
        return self.env | {"RUSTC": str(rustc), "RUSTC_WRAPPER": "", "RUSTC_WORKSPACE_WRAPPER": "",
                           "CARGO": str(cargo), "CARGO_TARGET_DIR": str(target), "CARGO_INCREMENTAL": "0",
                           "CARGO_BUILD_JOBS": "1", "CARGO_PROFILE_DEV_DEBUG": "0", "CARGO_PROFILE_TEST_DEBUG": "0"}

    def build_command(self, name):
        executable = self.command(name)
        if name == "cargo" and self.env["RUSTC"] != str(self.command("rustc")):
            raise ToolchainFailure("TOOLCHAIN_SELECTION_MISMATCH")
        return executable
