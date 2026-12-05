"""Verify runner-installed Rustup without selecting an arbitrary PATH executable."""

from dataclasses import dataclass
from hashlib import file_digest
import os
from pathlib import Path
import re
import stat
import struct


HOMEBREW_INTEL = Path("/usr/local")
KEG_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:_[0-9]+)?")
MAX_RUSTUP_BYTES = 256 << 20
RUSTUP_EXECVE_FAILED = b"ASF_D21_RUSTUP_LAUNCH_FAILURE"
EXECUTE_RUSTUP = (
    "import os,sys\n"
    "try:\n    os.execv(sys.argv[1], ['rustup', *sys.argv[2:]])\n"
    "except OSError:\n    print('ASF_D21_RUSTUP_LAUNCH_FAILURE', flush=True)\n"
    "    raise SystemExit(126)\n"
)


class RustupError(ValueError):
    def __init__(self, code, home_state=None):
        self.code = code
        self.home_state = home_state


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
        raise RustupError("RUSTUP_OWNERSHIP_REJECTED")
    if not stat.S_ISLNK(info.st_mode):
        if info.st_mode & stat.S_IWOTH or info.st_mode & stat.S_IWGRP and not trusted_group(info.st_gid, owners):
            raise RustupError("RUSTUP_WRITABLE_BOUNDARY")


def checked_path(path, roots, owners):
    for hop in range(9):
        home, brew = roots
        root = next((scope for scope in (brew, home) if path.is_relative_to(scope)), None)
        if root is None:
            raise RustupError("RUSTUP_PREFIX_REJECTED")
        # A trust root itself cannot be a shortcut to a different directory.
        original = root.lstat()
        trusted_entry(original, owners)
        if root.resolve(strict=True) != root or not stat.S_ISDIR(original.st_mode):
            raise RustupError("RUSTUP_PREFIX_REJECTED")
        remainder = path.relative_to(root).parts
        current = root
        for index, name in enumerate(remainder):
            current /= name
            try:
                info = current.lstat()
            except FileNotFoundError:
                if hop:
                    raise RustupError("RUSTUP_BROKEN_LINK") from None
                raise
            trusted_entry(info, owners)
            if stat.S_ISLNK(info.st_mode):
                to = Path(os.readlink(current))
                # Normalize without following any new links. Re-enter the
                # bounded walk only after the new path meets its trust root.
                path = Path(os.path.normpath((current.parent / to).joinpath(*remainder[index + 1:])))
                break
            if index != len(remainder) - 1 and not stat.S_ISDIR(info.st_mode):
                raise RustupError("RUSTUP_FORMAT_REJECTED")
        else:
            if path.is_relative_to(brew):
                parts = path.relative_to(brew).parts
                if (len(parts) not in (5, 6) or parts[:2] != ("Cellar", "rustup") or
                        not KEG_VERSION.fullmatch(parts[2]) or
                        parts[3:] not in {("bin", "rustup"), ("libexec", "bin", "rustup"),
                                          ("libexec", "bin", "rustup-init")}):
                    raise RustupError("RUSTUP_PREFIX_REJECTED")
                return path, "HOMEBREW" if hop else "HOMEBREW_CANONICAL"
            if hop or path != home / ".cargo/bin/rustup":
                raise RustupError("RUSTUP_PREFIX_REJECTED")
            return path, "HOME"
    raise RustupError("RUSTUP_LINK_LIMIT")


def machine(stream, size):
    head = stream.read(8)
    if len(head) != 8:
        raise RustupError("RUSTUP_FORMAT_REJECTED")
    magic = head[:4]
    if magic == b"\xcf\xfa\xed\xfe":
        if size < 32 or struct.unpack("<I", head[4:])[0] != 0x01000007:
            raise RustupError("RUSTUP_ARCHITECTURE_REJECTED")
        return "MACH_O_X86_64"
    universal = {
        b"\xca\xfe\xba\xbe": (">", "IIIII"), b"\xca\xfe\xba\xbf": (">", "IIQQII"),
        b"\xbe\xba\xfe\xca": ("<", "IIIII"), b"\xbf\xba\xfe\xca": ("<", "IIQQII"),
    }
    if magic not in universal:
        raise RustupError("RUSTUP_FORMAT_REJECTED")
    endian, layout = universal[magic]
    entries = struct.unpack(endian + "I", head[4:])[0]
    layout = struct.Struct(endian + layout)
    if not 1 <= entries <= 16 or 8 + entries * layout.size > size:
        raise RustupError("RUSTUP_FORMAT_REJECTED")
    table = stream.read(entries * layout.size)
    for kind, _, offset, length, *_ in layout.iter_unpack(table):
        if not (8 + len(table) <= offset <= size - length and length >= 32):
            raise RustupError("RUSTUP_FORMAT_REJECTED")
        if kind == 0x01000007:
            stream.seek(offset)
            if stream.read(8) != b"\xcf\xfa\xed\xfe\x07\x00\x00\x01":
                raise RustupError("RUSTUP_ARCHITECTURE_REJECTED")
            return "MACH_O_UNIVERSAL_X86_64"
    raise RustupError("RUSTUP_ARCHITECTURE_REJECTED")


def executable_identity(path, owners):
    before = path.lstat()
    trusted_entry(before, owners)
    if (path.resolve(strict=True) != path or not stat.S_ISREG(before.st_mode) or
            not before.st_mode & 0o111 or not 0 < before.st_size <= MAX_RUSTUP_BYTES):
        raise RustupError("RUSTUP_FORMAT_REJECTED")
    fields = ("st_dev", "st_ino", "st_size", "st_mode", "st_mtime_ns")
    with path.open("rb") as stream:
        flavor = machine(stream, before.st_size)
        stream.seek(0)
        digest = file_digest(stream, "sha256").hexdigest()
        during = os.fstat(stream.fileno())
    after = path.lstat()
    if any(getattr(before, field) != getattr(info, field) for field in fields for info in (during, after)):
        raise RustupError("RUSTUP_IDENTITY_CHANGED")
    return digest, flavor


@dataclass(frozen=True)
class Rustup:
    path: Path
    digest: str
    format: str
    origin: str
    home_state: str
    roots: tuple
    owners: frozenset

    def recheck(self):
        try:
            resolved, _ = checked_path(self.path, self.roots, self.owners)
            actual = executable_identity(resolved, self.owners)
        except (OSError, RustupError):
            raise RustupError("RUSTUP_IDENTITY_CHANGED", self.home_state) from None
        if resolved != self.path or actual != (self.digest, self.format):
            raise RustupError("RUSTUP_IDENTITY_CHANGED", self.home_state)

    def matches_version(self, version):
        return self.origin == "HOME" or self.path.relative_to(self.roots[1]).parts[2].split("_")[0] == version


def discover(home, brew=HOMEBREW_INTEL):
    owners = frozenset((0, os.geteuid()))
    roots = (home, brew)

    def probe(path):
        actual, origin = checked_path(path, roots, owners)
        if actual.is_relative_to(brew) and actual.relative_to(brew).parts[3:] == ("bin", "rustup"):
            info = actual.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise RustupError("RUSTUP_FORMAT_REJECTED")
            with actual.open("rb") as stream:
                wrapper = stream.read(2) == b"#!"
            if wrapper:
                # The formula wraps the real installer to supply fallback
                # settings. Select the same keg's native binary directly.
                # Never interpret or run the wrapper or its global settings.
                keg = actual.parent.parent
                actual, _ = checked_path(keg / "libexec/bin/rustup", roots, owners)
                if actual.parent != keg / "libexec/bin" or actual.name not in {"rustup", "rustup-init"}:
                    raise RustupError("RUSTUP_PREFIX_REJECTED")
                origin = "HOMEBREW_WRAPPED"
        digest, flavor = executable_identity(actual, owners)
        return actual, digest, flavor, origin

    try:
        home_candidate = probe(home / ".cargo/bin/rustup")
    except FileNotFoundError:
        home_state = "HOME_MISSING"
    except RustupError as error:
        home_state = error.code
    except OSError:
        home_state = "HOME_STAT_REJECTED"
    else:
        return Rustup(*home_candidate, "HOME_VERIFIED", roots, owners)

    for path in (brew / "opt/rustup/bin/rustup", brew / "bin/rustup"):
        try:
            selected = probe(path)
        except FileNotFoundError:
            continue
        except RustupError as error:
            raise RustupError(error.code, home_state) from None
        except OSError:
            raise RustupError("RUSTUP_STAT_REJECTED", home_state) from None
        return Rustup(*selected, home_state, roots, owners)
    raise RustupError("RUSTUP_HOMEBREW_MISSING" if home_state == "HOME_MISSING" else home_state, home_state)
