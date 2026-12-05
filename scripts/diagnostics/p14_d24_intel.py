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
PINNED_RUSTUP_INIT_KEG = "1.29.0"
# Native member from the pinned formula's Intel Sonoma bottle, verified
# against the archive checksum in homebrew-core cfffe64fa6fc4d56b3b2299ce07f224191098b6a.
INTEL_BOTTLE_MEMBER_SHA256 = "bd62297326e4a1dd7b3f2fe177557186c96b7c6916fd75d255cc95990ccf5917"
INTEL_BOTTLE_MEMBER_BYTES = 12_595_732
KEG_VERSION = re.compile(r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}(?:_[0-9]{1,6})?")
MAX_RUSTUP_BYTES = 256 << 20
MAX_WRAPPER_BYTES = 1024
MACH_O_THIN = b"\xcf\xfa\xed\xfe"
MACH_O_FAT = {
    b"\xca\xfe\xba\xbe": (">", "IIIII"), b"\xca\xfe\xba\xbf": (">", "IIQQII"),
    b"\xbe\xba\xfe\xca": ("<", "IIIII"), b"\xbf\xba\xfe\xca": ("<", "IIQQII"),
}
IDENTITY = ("st_dev", "st_ino", "st_uid", "st_gid", "st_mode", "st_size", "st_mtime_ns", "st_ctime_ns")
MEMBERS = {
    ("bin", "rustup"): "BIN_RUSTUP",
    ("bin", "rustup-init"): "BIN_RUSTUP_INIT",
    ("libexec", "bin", "rustup"): "LIBEXEC_RUSTUP",
    ("libexec", "bin", "rustup-init"): "LIBEXEC_RUSTUP_INIT",
}
NATIVE_MEMBERS = {"rustup", "rustup-init"}
RUSTUP_EXECVE_FAILED = b"ASF_D24_RUSTUP_LAUNCH_FAILURE"
EXECUTE_RUSTUP = (
    "import os,sys\n"
    "try:\n    os.execv(sys.argv[1], ['rustup', *sys.argv[2:]])\n"
    "except OSError:\n"
    "    print('ASF_D24_RUSTUP_LAUNCH_FAILURE', flush=True)\n"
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
                report["approvedRoot"] = "HOME"
                return path, "HOME"
            if len(parts) not in (5, 6) or parts[:2] != ("Cellar", "rustup"):
                raise RustupError("RUSTUP_PREFIX_REJECTED", "UNEXPECTED_CELLAR_STRUCTURE")
            if not KEG_VERSION.fullmatch(parts[2]):
                raise RustupError("RUSTUP_PREFIX_REJECTED", "UNEXPECTED_KEG_VERSION")
            layout = MEMBERS.get(parts[3:])
            if layout is None:
                raise RustupError("RUSTUP_PREFIX_REJECTED", "UNEXPECTED_CELLAR_MEMBER")
            if layout == "BIN_RUSTUP_INIT" and parts[2] != PINNED_RUSTUP_INIT_KEG:
                raise RustupError("RUSTUP_PREFIX_REJECTED", "RUSTUP_INIT_KEG_NOT_PINNED")
            if not keg:
                report.update(approvedRoot="HOMEBREW", kegVersion=parts[2], layout=layout)
            return path, "HOMEBREW" if hop else "HOMEBREW_CANONICAL"
    raise RustupError("RUSTUP_LINK_LIMIT", "MAXIMUM_SYMLINK_HOPS")


@contextmanager
def read_regular(path, owners, observation):
    before = lstat(path)
    observation.update(bytes=before.st_size if 0 <= before.st_size <= MAX_RUSTUP_BYTES else None,
                       owner="ROOT" if before.st_uid == 0 else "RUNNER" if before.st_uid == os.geteuid() else "OTHER",
                       groupWritable=bool(before.st_mode & stat.S_IWGRP),
                       worldWritable=bool(before.st_mode & stat.S_IWOTH))
    trusted_entry(before, owners)
    observation["permissionsVerified"] = True
    if not stat.S_ISREG(before.st_mode) or not before.st_mode & 0o111 or not 0 < before.st_size <= MAX_RUSTUP_BYTES:
        raise RustupError("RUSTUP_FORMAT_REJECTED", "EXECUTABLE_MEMBER_TYPE_MODE_OR_SIZE")
    with directory_entry(path) as (parent, name):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(name, flags, dir_fd=parent), "rb") as stream:
            if identity(os.fstat(stream.fileno())) != identity(before):
                raise RustupError("RUSTUP_IDENTITY_CHANGED", "MEMBER_CHANGED_BEFORE_OPEN")
            yield stream, before
            if identity(os.fstat(stream.fileno())) != identity(before) or identity(lstat(path)) != identity(before):
                raise RustupError("RUSTUP_IDENTITY_CHANGED", "MEMBER_CHANGED_DURING_READ")
            observation["identityStable"] = True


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
    if magic == MACH_O_THIN:
        verify_intel_slice(stream, 0, size)
        return "MACH_O_X86_64"
    if magic not in MACH_O_FAT:
        raise RustupError("RUSTUP_FORMAT_REJECTED", "MACH_O_MAGIC_REQUIRED")
    endian, layout = MACH_O_FAT[magic]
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


def classify_header(stream):
    head = stream.read(4)
    stream.seek(0)
    if head.startswith(b"#!"):
        return "SCRIPT"
    if head == MACH_O_THIN:
        return "MACH_O_THIN"
    if head in MACH_O_FAT:
        return "MACH_O_UNIVERSAL"
    return "UNKNOWN"


def read_native(stream, info, observation):
    architecture = machine(stream, info.st_size)
    observation["executableFormat"] = architecture
    stream.seek(0)
    return architecture, file_digest(stream, "sha256").hexdigest()


def alias_identity(alias, target, roots, owners, keg, report, *, bottle):
    try:
        info = lstat(alias)
    except FileNotFoundError:
        raise RustupError("RUSTUP_WRAPPER_TARGET_REJECTED",
                          "BOTTLE_ALIAS_MISSING" if bottle else "LIBEXEC_MEMBER_MISSING") from None
    trusted_entry(info, owners)
    if bottle:
        if not stat.S_ISLNK(info.st_mode):
            raise RustupError("RUSTUP_BOTTLE_PROVENANCE_REJECTED", "BOTTLE_ALIAS_NOT_SYMLINK")
        resolved, _ = checked_path(alias, roots, owners, report, keg=keg)
        with directory_entry(alias) as (parent, name):
            direct = os.readlink(name, dir_fd=parent) == "rustup-init"
        if not direct or resolved != target:
            raise RustupError("RUSTUP_BOTTLE_PROVENANCE_REJECTED", "BOTTLE_ALIAS_IDENTITY_MISMATCH")
    elif native_member(alias, roots, owners, keg, report) != target:
        raise RustupError("RUSTUP_WRAPPER_TARGET_REJECTED", "RUSTUP_ALIAS_DISAGREES_WITH_WRAPPER")
    if identity(lstat(alias)) != identity(info):
        raise RustupError("RUSTUP_IDENTITY_CHANGED", "ALIAS_CHANGED_DURING_READ")
    report.update(sameKegAlias=True, aliasKind="SYMLINK" if stat.S_ISLNK(info.st_mode) else "CANONICAL_MEMBER")
    return alias, identity(info)


def probe(path, roots, owners, report):
    report.update(phase="CANDIDATE", wrapperLimitBytes=MAX_WRAPPER_BYTES)
    actual, origin = checked_path(path, roots, owners, report)
    layout, keg = report.get("layout"), actual.parent.parent
    wrapper_identity, alias = None, None
    member = report.setdefault("member", {})
    with read_regular(actual, owners, member) as (stream, info):
        header = classify_header(stream)
        member["headerFormat"] = header
        if header == "SCRIPT":
            report["phase"] = "WRAPPER"
            if layout not in {"BIN_RUSTUP", "BIN_RUSTUP_INIT"}:
                raise RustupError("RUSTUP_FORMAT_REJECTED", "WRAPPER_LAYOUT_NOT_APPROVED")
            if info.st_size > MAX_WRAPPER_BYTES:
                raise RustupError("RUSTUP_WRAPPER_TARGET_REJECTED", "WRAPPER_SIZE_EXCEEDED")
            payload = stream.read(MAX_WRAPPER_BYTES + 1)
            expected = approved_wrapper(payload, keg, roots[1], actual.name)
            wrapper_identity = (actual, identity(info), sha256(payload).hexdigest())
        else:
            report["phase"] = "EXECUTABLE"
            if header == "UNKNOWN":
                raise RustupError("RUSTUP_FORMAT_REJECTED", "MACH_O_MAGIC_REQUIRED")
            flavor, digest = read_native(stream, info, member)

    if wrapper_identity is not None:
        report["phase"] = "WRAPPER_MEMBER"
        actual = native_member(expected, roots, owners, keg, report)
        alias = alias_identity(keg / "libexec/bin/rustup", actual, roots, owners, keg, report, bottle=False)
        target = report.setdefault("nativeTarget", {})
        with read_regular(actual, owners, target) as (stream, info):
            target["headerFormat"] = classify_header(stream)
            flavor, digest = read_native(stream, info, target)
        if identity(lstat(wrapper_identity[0])) != wrapper_identity[1]:
            raise RustupError("RUSTUP_IDENTITY_CHANGED", "WRAPPER_CHANGED_DURING_TARGET_VERIFICATION")
        origin = "HOMEBREW_WRAPPED"
        report["wrapperVerified"] = True
    elif layout == "BIN_RUSTUP_INIT":
        report["phase"] = "BOTTLE_MEMBER"
        if (info.st_size, digest) != (INTEL_BOTTLE_MEMBER_BYTES, INTEL_BOTTLE_MEMBER_SHA256):
            raise RustupError("RUSTUP_BOTTLE_PROVENANCE_REJECTED", "PINNED_INTEL_BOTTLE_MEMBER_MISMATCH")
        alias = alias_identity(keg / "bin/rustup", actual, roots, owners, keg, report, bottle=True)
        origin = "HOMEBREW_PINNED_BOTTLE"
        report["bottleMemberVerified"] = True

    if alias is not None and identity(lstat(alias[0])) != alias[1]:
        raise RustupError("RUSTUP_IDENTITY_CHANGED", "ALIAS_CHANGED_DURING_TARGET_VERIFICATION")
    if identity(lstat(actual)) != identity(info):
        raise RustupError("RUSTUP_IDENTITY_CHANGED", "TARGET_CHANGED_DURING_VERIFICATION")
    report.update(phase="VERIFIED", executableFormat=flavor, origin=origin)
    return actual, digest, flavor, origin, identity(info), wrapper_identity, alias


@dataclass(frozen=True)
class Rustup:
    path: Path
    digest: str
    format: str
    origin: str
    native_identity: tuple
    wrapper_identity: tuple | None
    alias_identity: tuple | None
    candidate: Path
    selected_name: str
    roots: tuple
    owners: frozenset
    observations: tuple

    def evidence(self):
        return {
            "homeState": "HOME_VERIFIED" if self.selected_name == "HOME" else self.observations[0]["classification"],
            "selectedCandidate": self.selected_name,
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
        expected = (self.path, self.digest, self.format, self.origin, self.native_identity,
                    self.wrapper_identity, self.alias_identity)
        if current != expected:
            raise RustupError("RUSTUP_IDENTITY_CHANGED", "LAUNCH_PROVENANCE_DIFFERS")

    def matches_version(self, version):
        return self.origin == "HOME" or self.path.relative_to(self.roots[1]).parts[2].split("_")[0] == version


def discover(home, brew=HOMEBREW_INTEL):
    owners = frozenset((0, os.geteuid()))
    roots = (home, brew)
    attempts = []
    selected, rejection = None, None
    for name, path in (("HOME", home / ".cargo/bin/rustup"), ("BREW_OPT", brew / "opt/rustup/bin/rustup"),
                       ("BREW_BIN", brew / "bin/rustup")):
        # Observe all three fixed locations within the existing deadline. Once
        # the policy selects or rejects, later results can only add evidence.
        considered = selected is None and rejection is None
        report = {"candidate": name, "policyConsidered": considered}
        attempts.append(report)
        try:
            verified = probe(path, roots, owners, report)
        except FileNotFoundError:
            if report["phase"] != "CANDIDATE":
                report.update(classification="RUSTUP_MEMBER_MISSING", predicate="VERIFIED_LAYOUT_MEMBER_DISAPPEARED")
                if considered and name != "HOME":
                    rejection = report
            else:
                report.update(classification="HOME_MISSING" if name == "HOME" else "MISSING", predicate="CANDIDATE_MISSING")
        except ProvenanceTimeout as error:
            report.update(classification=error.code, predicate=error.predicate)
            raise RustupError(error.code, error.predicate, {"discovery": attempts, "decisionCandidate": name,
                                                          "predicate": error.predicate}) from None
        except (OSError, RustupError) as error:
            code, predicate = ((error.code, error.predicate) if isinstance(error, RustupError) else
                               ("RUSTUP_STAT_REJECTED", "FILESYSTEM_CHECK_FAILED"))
            report.update(classification=code, predicate=predicate)
            if considered and name != "HOME":
                rejection = report
        else:
            report["classification"] = "VERIFIED"
            if considered:
                selected = (*verified, path, name)
    if selected is not None:
        return Rustup(*selected, roots, owners, tuple(attempts))
    home_state = attempts[0]["classification"]
    if rejection is not None:
        raise RustupError(rejection["classification"], rejection["predicate"],
                          {"homeState": home_state, "discovery": attempts, "decisionCandidate": rejection["candidate"],
                           "predicate": rejection["predicate"]})
    code = "RUSTUP_HOMEBREW_MISSING" if home_state == "HOME_MISSING" else home_state
    predicate = attempts[0]["predicate"]
    raise RustupError(code, predicate, {"homeState": home_state, "discovery": attempts, "predicate": predicate})
