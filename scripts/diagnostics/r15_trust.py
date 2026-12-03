"""Verify the native host and the exact executable module closure used by D15."""

import ctypes
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import stat

from ci_privacy import is_link
from r15_catalog import WindowsCatalog

MANAGEMENT = "Microsoft.PowerShell.Management"
UTILITY = "Microsoft.PowerShell.Utility"
MANIFESTS = {
    MANAGEMENT: ("eefcb906-b326-4e99-9f54-8b4bb6ef3c6d", "91ea580e6bbc54148eadac5e8018f6e6edfd04bcd3cf07489a9028fdeea948a0"),
    UTILITY: ("1da87e53-152b-403e-98dc-74d7b4d63d59", "c09df190addc67f7c6c38e7ea1dca719fd87807107f688c3f60ed8816e1c48a6"),
}
UTILITY_SCRIPT = "f9232f3de3c94dd03caf40f54b22876c9d810c657c41e54ab2d10469b45f26b5"
ASSEMBLIES = {MANAGEMENT: "Microsoft.PowerShell.Commands.Management", UTILITY: "Microsoft.PowerShell.Commands.Utility"}
ENGINE = ("System.Management.Automation", "Microsoft.PowerShell.ConsoleHost")


def require(ok):
    if not ok:
        raise ValueError("Invalid system-module provenance")


def canonical(path):
    # Inspect ancestors before resolving any descendant.
    require(path.is_absolute() and not str(path).startswith("\\\\") and ".." not in path.parts and
            ctypes.WinDLL("kernel32", winmode=0x800).GetDriveTypeW(path.anchor) in {3, 6})
    for entry in (*reversed(path.parents), path):
        require(not is_link(entry.lstat()))
    require(path.resolve(strict=True) == path)
    return path


def filesystem_stamp(info):
    require(stat.S_ISREG(info.st_mode))
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink


@dataclass(frozen=True)
class Verified:
    path: Path
    digest: str
    stamp: tuple

    def current(self):
        try:
            path = canonical(self.path)
            with path.open("rb") as stream:
                return (filesystem_stamp(os.fstat(stream.fileno())) == self.stamp and sha256(stream.read(self.stamp[2] + 1)).hexdigest() == self.digest
                        and filesystem_stamp(path.lstat()) == self.stamp)
        except (ValueError, OSError):
            return False


def component(path, catalog, expected=None):
    canonical(path)
    before = path.lstat()
    require(0 < before.st_size <= 16 * 1024 * 1024)
    stamp = filesystem_stamp(before)
    with path.open("rb") as stream:
        require(filesystem_stamp(os.fstat(stream.fileno())) == stamp)
        payload = stream.read(before.st_size + 1)
        require(len(payload) == before.st_size)
        digest = sha256(payload).hexdigest()
        require(expected is None or digest == expected)
        stream.seek(0)
        require(catalog.verify_file(path, stream, canonical) and
                filesystem_stamp(os.fstat(stream.fileno())) == filesystem_stamp(path.lstat()) == stamp)
    return Verified(path, digest, stamp)


@dataclass(frozen=True)
class WindowsInstallation:
    root: Path
    home: Path
    shell: Verified
    engine: dict
    machine: Path
    catalog: WindowsCatalog

    def assembly(self, name):
        # The Windows PowerShell 5.1 components use this fixed Microsoft strong-name
        # identity. Windows catalog trust verifies executable bytes independently.
        folder = self.root / "Microsoft.NET/assembly/GAC_MSIL" / name
        return canonical(folder / "v4.0_3.0.0.0__31bf3856ad364e35" / (name + ".dll"))

    def valid(self):
        return self.shell.current() and all(item.current() for item in self.engine.values())


def installation(parent):
    from winreg import HKEY_LOCAL_MACHINE, OpenKey, QueryValueEx

    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.WinDLL("kernel32", winmode=0x800).GetWindowsDirectoryW(buffer, len(buffer))
    require(0 < length < len(buffer) and Path(parent["SystemRoot"]) == Path(buffer.value))
    root = canonical(Path(buffer.value))
    home = canonical(root / "System32/WindowsPowerShell/v1.0")
    native = WindowsCatalog(root)
    with OpenKey(HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion") as key:
        program_files = Path(QueryValueEx(key, "ProgramFilesDir")[0])
    require(program_files.is_absolute() and not str(program_files).startswith("\\\\") and ".." not in program_files.parts)
    machine = program_files / "WindowsPowerShell/Modules"
    base = WindowsInstallation(root, home, component(home / "powershell.exe", native), {}, machine, native)
    engine = {name: component(base.assembly(name), native) for name in ENGINE}
    return WindowsInstallation(root, home, base.shell, engine, machine, native)


@dataclass(frozen=True)
class Modules:
    path: Path
    sources: dict
    assemblies: dict
    files: dict

    def valid(self):
        try:
            for name in self.sources:
                directory = canonical(self.path / name)
                expected = self.files[name]
                if {item.name for item in directory.iterdir()} != set(expected):
                    return False
                if not all(item.current() for item in (*self.sources[name], *expected.values())):
                    return False
            return {item.name for item in canonical(self.path).iterdir()} == set(self.sources)
        except (ValueError, OSError):
            return False


def stage_modules(native, root):
    root.mkdir()
    canonical(root)
    sources, assemblies, staged = {}, {}, {}
    for name, (_, expected) in MANIFESTS.items():
        relative = native.home / "Modules" / name
        manifest = component(relative / (name + ".psd1"), native.catalog, expected)
        assembly = component(native.assembly(ASSEMBLIES[name]), native.catalog)
        required = [manifest, assembly]
        if name == UTILITY:
            required.append(component(relative / (name + ".psm1"), native.catalog, UTILITY_SCRIPT))
        # The pinned stock manifests declare these nested DLL/script members and
        # have no other executable manifest references. Keep their exact bytes.
        sources[name], assemblies[name] = required, assembly
        folder = root / name
        folder.mkdir()
        known = {}
        for original in required:
            target = folder / original.path.name
            require(original.current())
            with target.open("xb") as stream:
                stream.write(original.path.read_bytes())
            with target.open("rb") as stream:
                info = os.fstat(stream.fileno())
                require(sha256(stream.read(info.st_size + 1)).hexdigest() == original.digest)
            known[target.name] = Verified(canonical(target), original.digest, filesystem_stamp(info))
        staged[name] = known
    modules = Modules(root, sources, assemblies, staged)
    require(modules.valid())
    return modules
