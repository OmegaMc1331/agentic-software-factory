"""Verify the runner's Rustup provenance and invoke the native member directly."""

from contextlib import contextmanager
from dataclasses import dataclass
import errno
from hashlib import file_digest, sha256
import os
from pathlib import Path
import re
import signal
import stat
import struct


HOMEBREW_INTEL = Path("/usr/local")
PINNED_WRAPPER_KEG = "1.29.0"
KEG_VERSION = re.compile(r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}(?:_[0-9]{1,6})?")
MAX_RUSTUP_BYTES = 256 << 20
MAX_WRAPPER_BYTES = 1024
IDENTITY = ("st_dev", "st_ino", "st_uid", "st_gid", "st_mode", "st_size", "st_mtime_ns", "st_ctime_ns")
MEMBERS = {
    ("bin", "rustup"): "BIN_RUSTUP",
    ("bin", "rustup-init"): "BIN_RUSTUP_INIT",
    ("libexec", "bin", "rustup"): "LIBEXEC_RUSTUP",
    ("libexec", "bin", "rustup-init"): "LIBEXEC_RUSTUP_INIT",
}
NATIVE_MEMBERS = {"rustup", "rustup-init"}
RUSTUP_EXECVE_FAILED = b"ASF_D23_RUSTUP_LAUNCH_FAILURE"
EXECUTE_RUSTUP = (
    "import os,sys\n"
    "try:\n    os.execv(sys.argv[1], ['rustup', *sys.argv[2:]])\n"
    "except OSError:\n"
    "    print('ASF_D23_RUSTUP_LAUNCH_FAILURE', flush=True)\n"
    "    raise SystemExit(126)\n"
)


class RustupError(ValueError):
    def __init__(self, code, predicate, evidence=None):
        self.code = code
        self.predicate = predicate
        self.evidence = evidence or {"predicate": predicate}
        super().__init__(predicate)


class ProvenanceTimeout(RustupError):
    pass


@contextmanager
def provenance_deadline(seconds, code):
    def expired(_signum, _frame):
        raise ProvenanceTimeout(code, "BOUNDED_PROVENANCE_DEADLINE")

    if seconds <= 0:
        expired(None, None)
    old_handler = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)


def identity(info):
    return tuple(getattr(info, field) for field in IDENTITY)


@contextmanager
def directory_entry(path):
    # As in the D22 observer, keep all parent lookups descriptor-relative.
    if path.anchor != "/" or ".." in path.parts:
        raise RustupError("RUSTUP_PREFIX_REJECTED", "ABSOLUTE_POSIX_PATH_REQUIRED")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open("/", flags)
    try:
        for component in path.parts[1:-1]:
            try:
                child = os.open(component, flags, dir_fd=directory)
            except OSError as error:
                if error.errno in {errno.ENOTDIR, errno.ELOOP}:
                    info = os.stat(component, dir_fd=directory, follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode):
                        raise RustupError("RUSTUP_PREFIX_REJECTED", "NONCANONICAL_ANCESTOR") from None
                raise
            os.close(directory)
            directory = child
        yield directory, path.name or "."
    finally:
        os.close(directory)


def lstat(path):
    with directory_entry(path) as (parent, name):
        return os.stat(name, dir_fd=parent, follow_symlinks=False)


def trusted_group(gid, owners):
    import grp
    import pwd

    try:
        group = grp.getgrgid(gid)
        users = pwd.getpwall()
        if len(users) > 1024 or len(group.gr_mem) > 256:
            return False
        members = {user.pw_uid for user in users if user.pw_gid == gid}
        members.update(pwd.getpwnam(name).pw_uid for name in group.gr_mem)
        return members <= owners
    except (OSError, KeyError):
        return False


def trusted_entry(info, owners):
    if info.st_uid not in owners:
        raise RustupError("RUSTUP_OWNERSHIP_REJECTED", "OWNER_OUTSIDE_TRUST_SET")
    if not stat.S_ISLNK(info.st_mode):
        if info.st_mode & stat.S_IWOTH:
            raise RustupError("RUSTUP_WRITABLE_BOUNDARY", "WORLD_WRITABLE")
        if info.st_mode & stat.S_IWGRP and not trusted_group(info.st_gid, owners):
            raise RustupError("RUSTUP_WRITABLE_BOUNDARY", "GROUP_WRITABLE_WITHOUT_TRUST")


def follow_link(current, remainder):
    with directory_entry(current) as (parent, name):
        target = Path(os.readlink(name, dir_fd=parent))
    # Leading relative parent steps name canonical ancestors of the link.
    # A parent step after an ordinary component might conceal another link.
    parts = list(target.parts)
    if not target.is_absolute():
        while parts and parts[0] == "..":
            parts.pop(0)
    if ".." in parts:
        raise RustupError("RUSTUP_PREFIX_REJECTED", "AMBIGUOUS_LINK_PARENT")
    return Path(os.path.normpath((current.parent / target).joinpath(*remainder)))


def checked_path(path, roots, owners, report, *, keg=None):
    home, brew = roots
    counter = "wrapperLinkHops" if keg else "linkHops"
    for hop in range(9):
        report[counter] = max(report.get(counter, 0), hop)
        if keg and not path.is_relative_to(keg):
            raise RustupError("RUSTUP_WRAPPER_TARGET_REJECTED", "LINK_DESTINATION_OUTSIDE_EXPECTED_KEG")
        root = next((base for base in (brew, home) if path.is_relative_to(base)), None)
        if root is None:
            raise RustupError("RUSTUP_PREFIX_REJECTED", "LINK_DESTINATION_OUTSIDE_APPROVED_ROOTS")
        root_info = lstat(root)
        trusted_entry(root_info, owners)
        if not stat.S_ISDIR(root_info.st_mode):
            raise RustupError("RUSTUP_PREFIX_REJECTED", "NONCANONICAL_OR_INVALID_TRUST_ROOT")
        current = root
        parts = path.relative_to(root).parts
        for index, name in enumerate(parts):
            current /= name
            try:
                info = lstat(current)
            except FileNotFoundError:
                if hop:
                    raise RustupError("RUSTUP_BROKEN_LINK", "LINK_MEMBER_MISSING") from None
                raise
            trusted_entry(info, owners)
            if stat.S_ISLNK(info.st_mode):
                path = follow_link(current, parts[index + 1:])
                break
            if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
                raise RustupError("RUSTUP_FORMAT_REJECTED", "INTERMEDIATE_NOT_DIRECTORY")
        else:
            if root == home:
                if hop or path != home / ".cargo/bin/rustup":
                    raise RustupError("RUSTUP_PREFIX_REJECTED", "HOME_LAYOUT_REJECTED")
                return path, "HOME"
            if len(parts) not in (5, 6) or parts[:2] != ("Cellar", "rustup"):
                raise RustupError("RUSTUP_PREFIX_REJECTED", "UNEXPECTED_CELLAR_STRUCTURE")
            if not KEG_VERSION.fullmatch(parts[2]):
                raise RustupError("RUSTUP_PREFIX_REJECTED", "UNEXPECTED_KEG_VERSION")
            layout = MEMBERS.get(parts[3:])
            if layout is None:
                raise RustupError("RUSTUP_PREFIX_REJECTED", "UNEXPECTED_CELLAR_MEMBER")
            if layout == "BIN_RUSTUP_INIT" and parts[2] != PINNED_WRAPPER_KEG:
                raise RustupError("RUSTUP_PREFIX_REJECTED", "RUSTUP_INIT_KEG_NOT_PINNED")
            if not keg:
                report.update(kegVersion=parts[2], layout=layout)
            return path, "HOMEBREW" if hop else "HOMEBREW_CANONICAL"
    raise RustupError("RUSTUP_LINK_LIMIT", "MAXIMUM_SYMLINK_HOPS")


@contextmanager
def read_regular(path, owners, maximum, rejected):
    before = lstat(path)
    trusted_entry(before, owners)
    if not stat.S_ISREG(before.st_mode) or not before.st_mode & 0o111 or not 0 < before.st_size <= maximum:
        raise RustupError(rejected, "EXECUTABLE_MEMBER_TYPE_MODE_OR_SIZE")
    with directory_entry(path) as (parent, name):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(name, flags, dir_fd=parent), "rb") as stream:
            if identity(os.fstat(stream.fileno())) != identity(before):
                raise RustupError("RUSTUP_IDENTITY_CHANGED", "MEMBER_CHANGED_BEFORE_OPEN")
            yield stream, before
            if identity(os.fstat(stream.fileno())) != identity(before) or identity(lstat(path)) != identity(before):
                raise RustupError("RUSTUP_IDENTITY_CHANGED", "MEMBER_CHANGED_DURING_READ")


def verify_intel_slice(stream, offset, size):
    stream.seek(offset)
    header = stream.read(32)
    if len(header) != 32:
        raise RustupError("RUSTUP_FORMAT_REJECTED", "EXECUTABLE_HEADER_SHORT")
    magic, cpu, _, kind, commands, command_bytes, _, _ = struct.unpack("<8I", header)
    if magic != 0xFEEDFACF or cpu != 0x01000007:
        raise RustupError("RUSTUP_ARCHITECTURE_REJECTED", "INTEL_MACH_O_REQUIRED")
    if kind != 2 or not (1 <= commands <= 1024 and commands * 8 <= command_bytes <= min(size - 32, 1 << 20)):
        raise RustupError("RUSTUP_FORMAT_REJECTED", "INVALID_MACH_O_EXECUTABLE_HEADER")
    end = offset + 32 + command_bytes
    for _ in range(commands):
        cursor = stream.tell()
        if cursor + 8 > end:
            raise RustupError("RUSTUP_FORMAT_REJECTED", "MACH_O_LOAD_COMMAND_BOUNDS")
        entry = stream.read(8)
        if len(entry) != 8:
            raise RustupError("RUSTUP_FORMAT_REJECTED", "MACH_O_LOAD_COMMAND_SHORT")
        _, length = struct.unpack("<II", entry)
        if length < 8 or length % 8 or cursor + length > end:
            raise RustupError("RUSTUP_FORMAT_REJECTED", "MACH_O_LOAD_COMMAND_BOUNDS")
        stream.seek(cursor + length)
    if stream.tell() != end:
        raise RustupError("RUSTUP_FORMAT_REJECTED", "MACH_O_LOAD_COMMAND_SIZE")


def machine(stream, size):
    head = stream.read(8)
    if len(head) != 8:
        raise RustupError("RUSTUP_FORMAT_REJECTED", "EXECUTABLE_HEADER_SHORT")
    magic = head[:4]
    if magic == b"\xcf\xfa\xed\xfe":
        verify_intel_slice(stream, 0, size)
        return "MACH_O_X86_64"
    universal = {
        b"\xca\xfe\xba\xbe": (">", "IIIII"), b"\xca\xfe\xba\xbf": (">", "IIQQII"),
        b"\xbe\xba\xfe\xca": ("<", "IIIII"), b"\xbf\xba\xfe\xca": ("<", "IIQQII"),
    }
    if magic not in universal:
        raise RustupError("RUSTUP_FORMAT_REJECTED", "MACH_O_MAGIC_REQUIRED")
    endian, layout = universal[magic]
    entries = struct.unpack(endian + "I", head[4:])[0]
    row = struct.Struct(endian + layout)
    if not 1 <= entries <= 16 or 8 + entries * row.size > size:
        raise RustupError("RUSTUP_FORMAT_REJECTED", "FAT_HEADER_BOUNDS")
    table = stream.read(entries * row.size)
    if len(table) != entries * row.size:
        raise RustupError("RUSTUP_FORMAT_REJECTED", "FAT_HEADER_SHORT")
    intel = False
    for kind, _, offset, length, *_ in row.iter_unpack(table):
        if not (8 + len(table) <= offset <= size - length and length >= 32):
            raise RustupError("RUSTUP_FORMAT_REJECTED", "FAT_SLICE_BOUNDS")
        if kind == 0x01000007:
            verify_intel_slice(stream, offset, length)
            intel = True
    if not intel:
        raise RustupError("RUSTUP_ARCHITECTURE_REJECTED", "INTEL_FAT_SLICE_REQUIRED")
    return "MACH_O_UNIVERSAL_X86_64"


def approved_wrapper(payload, keg, brew, member):
    # Homebrew env_script_all_files uses write_env_script for these exact
    # names. Compare the entire generated script. Never parse shell commands
    # or use the global fallback settings file named by the wrapper.
    names = ("rustup-init",) if member == "rustup-init" else ("rustup", "rustup-init")
    for name in names:
        target = keg / "libexec/bin" / name
        prefix = (
            f'#!/bin/bash\nRUSTUP_OVERRIDE_UNIX_FALLBACK_SETTINGS="{brew / "etc/rustup/settings.toml"}" '
            f'exec "{target}"'
        ).encode()
        if payload in (prefix + b' "$@"\n', prefix + b'  "$@"\n'):
            return target
    raise RustupError("RUSTUP_WRAPPER_TARGET_REJECTED", "UNEXPECTED_ENV_SCRIPT_OR_MEMBER")


def native_member(path, roots, owners, keg, report):
    try:
        member, _ = checked_path(path, roots, owners, report, keg=keg)
    except (FileNotFoundError, NotADirectoryError):
        raise RustupError("RUSTUP_WRAPPER_TARGET_REJECTED", "LIBEXEC_MEMBER_MISSING") from None
    if member.parent != keg / "libexec/bin" or member.name not in NATIVE_MEMBERS:
        raise RustupError("RUSTUP_WRAPPER_TARGET_REJECTED", "UNEXPECTED_LIBEXEC_MEMBER")
    return member


def probe(path, roots, owners, report):
    report["phase"] = "CANDIDATE"
    actual, origin = checked_path(path, roots, owners, report)
    wrapper_identity = None
    if report.get("layout") in {"BIN_RUSTUP", "BIN_RUSTUP_INIT"}:
        report["phase"] = "WRAPPER"
        # A legacy bin/rustup entry may itself be the native binary.
        with read_regular(actual, owners, MAX_RUSTUP_BYTES, "RUSTUP_FORMAT_REJECTED") as (stream, info):
            inspect_wrapper = actual.name == "rustup-init" or stream.read(2) == b"#!"
            if inspect_wrapper:
                if info.st_size > MAX_WRAPPER_BYTES:
                    raise RustupError("RUSTUP_WRAPPER_TARGET_REJECTED", "WRAPPER_SIZE_EXCEEDED")
                stream.seek(0)
                payload = stream.read(MAX_WRAPPER_BYTES + 1)
                keg = actual.parent.parent
                expected = approved_wrapper(payload, keg, roots[1], actual.name)
                wrapper_identity = (actual, identity(info), sha256(payload).hexdigest())
        if wrapper_identity:
            report["phase"] = "WRAPPER_MEMBER"
            resolved = native_member(expected, roots, owners, keg, report)
            if native_member(keg / "libexec/bin/rustup", roots, owners, keg, report) != resolved:
                raise RustupError("RUSTUP_WRAPPER_TARGET_REJECTED", "RUSTUP_ALIAS_DISAGREES_WITH_WRAPPER")
            actual, origin = resolved, "HOMEBREW_WRAPPED"
            report.update(wrapperVerified=True, sameKegAlias=True)
    report["phase"] = "EXECUTABLE"
    with read_regular(actual, owners, MAX_RUSTUP_BYTES, "RUSTUP_FORMAT_REJECTED") as (stream, info):
        flavor = machine(stream, info.st_size)
        stream.seek(0)
        digest = file_digest(stream, "sha256").hexdigest()
    report.update(phase="VERIFIED", executableFormat=flavor, origin=origin)
    return actual, digest, flavor, origin, identity(info), wrapper_identity


@dataclass(frozen=True)
class Rustup:
    path: Path
    digest: str
    format: str
    origin: str
    native_identity: tuple
    wrapper_identity: tuple | None
    candidate: Path
    roots: tuple
    owners: frozenset
    observations: tuple

    def evidence(self):
        return {
            "homeState": "HOME_VERIFIED" if len(self.observations) == 1 else self.observations[0]["classification"],
            "rustupOrigin": self.origin,
            "rustupExecutableFormat": self.format,
            "discovery": self.observations,
        }

    def recheck(self):
        try:
            current = probe(self.candidate, self.roots, self.owners, {})
        except ProvenanceTimeout:
            raise
        except (OSError, RustupError):
            raise RustupError("RUSTUP_IDENTITY_CHANGED", "LAUNCH_PROVENANCE_NO_LONGER_VERIFIES") from None
        if current != (self.path, self.digest, self.format, self.origin, self.native_identity, self.wrapper_identity):
            raise RustupError("RUSTUP_IDENTITY_CHANGED", "LAUNCH_PROVENANCE_DIFFERS")

    def matches_version(self, version):
        return self.origin == "HOME" or self.path.relative_to(self.roots[1]).parts[2].split("_")[0] == version


def discover(home, brew=HOMEBREW_INTEL):
    owners = frozenset((0, os.geteuid()))
    roots = (home, brew)
    attempts = []
    for name, path in (("HOME", home / ".cargo/bin/rustup"), ("BREW_OPT", brew / "opt/rustup/bin/rustup"),
                       ("BREW_BIN", brew / "bin/rustup")):
        report = {"candidate": name}
        attempts.append(report)
        try:
            selected = probe(path, roots, owners, report)
        except FileNotFoundError:
            if report["phase"] != "CANDIDATE":
                report.update(classification="RUSTUP_MEMBER_MISSING", predicate="VERIFIED_LAYOUT_MEMBER_DISAPPEARED")
                if name != "HOME":
                    raise RustupError(report["classification"], report["predicate"],
                                      {"homeState": attempts[0]["classification"], "discovery": attempts}) from None
            else:
                report.update(classification="HOME_MISSING" if name == "HOME" else "MISSING", predicate="CANDIDATE_MISSING")
        except ProvenanceTimeout as error:
            report.update(classification=error.code, predicate=error.predicate)
            raise RustupError(error.code, error.predicate, {"discovery": attempts}) from None
        except (OSError, RustupError) as error:
            code, predicate = ((error.code, error.predicate) if isinstance(error, RustupError) else
                               ("RUSTUP_STAT_REJECTED", "FILESYSTEM_CHECK_FAILED"))
            report.update(classification=code, predicate=predicate)
            if name != "HOME":
                raise RustupError(code, predicate, {"homeState": attempts[0]["classification"], "discovery": attempts}) from None
        else:
            report["classification"] = "VERIFIED"
            return Rustup(*selected, path, roots, owners, tuple(attempts))
    home_state = attempts[0]["classification"]
    code = "RUSTUP_HOMEBREW_MISSING" if home_state == "HOME_MISSING" else home_state
    raise RustupError(code, attempts[0]["predicate"], {"homeState": home_state, "discovery": attempts})
