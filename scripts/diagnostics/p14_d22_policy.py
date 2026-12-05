"""Observe the D21 Rustup discovery predicates without starting any candidate."""

from contextlib import contextmanager
from hashlib import file_digest
import errno
import json
import os
from pathlib import Path
import re
import stat
import struct


KEG_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:_[0-9]+)?")
MAX_RUSTUP_BYTES = 256 << 20
IDENTITY = ("st_dev", "st_ino", "st_size", "st_mode", "st_mtime_ns")
CANDIDATES = ("HOME", "BREW_OPT", "BREW_BIN")


class PredicateError(ValueError):
    def __init__(self, code, predicate):
        self.code = code
        self.predicate = predicate


class NoFollowFilesystem:
    """Anchor every lookup to directory descriptors and verify each path component."""

    @contextmanager
    def parent(self, path):
        if not path.is_absolute() or ".." in path.parts or path.anchor != "/":
            raise PredicateError("RUSTUP_PREFIX_REJECTED", "ABSOLUTE_POSIX_PATH_REQUIRED")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open("/", flags)
        try:
            for name in path.parts[1:-1]:
                try:
                    child = os.open(name, flags, dir_fd=directory)
                except OSError as error:
                    if error.errno in {errno.ENOTDIR, errno.ELOOP}:
                        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                        if stat.S_ISLNK(info.st_mode):
                            raise PredicateError("RUSTUP_PREFIX_REJECTED", "NONCANONICAL_ANCESTOR") from None
                    raise
                os.close(directory)
                directory = child
            yield directory, path.name or "."
        finally:
            os.close(directory)

    def lstat(self, path):
        with self.parent(path) as (directory, name):
            return os.stat(name, dir_fd=directory, follow_symlinks=False)

    def readlink(self, path):
        with self.parent(path) as (directory, name):
            return os.readlink(name, dir_fd=directory)

    @contextmanager
    def read_regular(self, path, expected):
        with self.parent(path) as (directory, name):
            # NONBLOCK prevents an exchanged pipe from blocking before fstat.
            with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory), "rb") as stream:
                opened = os.fstat(stream.fileno())
                if not stat.S_ISREG(opened.st_mode) or changed(expected, opened):
                    raise PredicateError("RUSTUP_IDENTITY_CHANGED", "IDENTITY_CHANGED_BEFORE_OPEN")
                yield stream

    @staticmethod
    def fstat(stream):
        return os.fstat(stream.fileno())


def changed(first, *later):
    return any(getattr(first, field) != getattr(info, field) for field in IDENTITY for info in later)


def trusted_group(gid, owners):
    # Same membership and bounds as D21. A failed lookup grants no trust.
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


def trusted_entry(info, owners, report):
    linked = stat.S_ISLNK(info.st_mode)
    report["ownership"] = "ROOT" if info.st_uid == 0 else "RUNNER" if info.st_uid in owners else "OTHER"
    report["worldWritable"] = None if linked else bool(info.st_mode & stat.S_IWOTH)
    report["groupWritability"] = "LINK" if linked else "UNCHECKED_GROUP" if info.st_mode & stat.S_IWGRP else "NOT_WRITABLE"
    if info.st_uid not in owners:
        raise PredicateError("RUSTUP_OWNERSHIP_REJECTED", "OWNER_OUTSIDE_TRUST_SET")
    if linked:
        return
    if report["worldWritable"]:
        raise PredicateError("RUSTUP_WRITABLE_BOUNDARY", "WORLD_WRITABLE")
    if info.st_mode & stat.S_IWGRP:
        eligible = trusted_group(info.st_gid, owners)
        report["groupWritability"] = "TRUSTED_GROUP_ONLY" if eligible else "GROUP_UNVERIFIED_OR_MIXED"
        if not eligible:
            raise PredicateError("RUSTUP_WRITABLE_BOUNDARY", "GROUP_WRITABLE_WITHOUT_TRUST")


def machine(stream, size, report):
    head = stream.read(8)
    if len(head) != 8:
        raise PredicateError("RUSTUP_FORMAT_REJECTED", "HEADER_TRUNCATED")
    magic = head[:4]
    if magic == b"\xcf\xfa\xed\xfe":
        report["machFormat"] = "MACH_O_THIN"
        if size < 32 or struct.unpack("<I", head[4:])[0] != 0x01000007:
            predicate = "THIN_SLICE_TOO_SHORT" if size < 32 else "THIN_NOT_X86_64"
            raise PredicateError("RUSTUP_ARCHITECTURE_REJECTED", predicate)
        report["architecture"] = "X86_64"
        return
    layouts = {
        b"\xca\xfe\xba\xbe": (">", "IIIII"), b"\xca\xfe\xba\xbf": (">", "IIQQII"),
        b"\xbe\xba\xfe\xca": ("<", "IIIII"), b"\xbf\xba\xfe\xca": ("<", "IIQQII"),
    }
    if magic not in layouts:
        report["machFormat"] = "OTHER"
        raise PredicateError("RUSTUP_FORMAT_REJECTED", "MACH_O_MAGIC")
    report["machFormat"] = "MACH_O_UNIVERSAL"
    endian, layout = layouts[magic]
    entries = struct.unpack(endian + "I", head[4:])[0]
    item = struct.Struct(endian + layout)
    if not 1 <= entries <= 16 or 8 + entries * item.size > size:
        raise PredicateError("RUSTUP_FORMAT_REJECTED", "UNIVERSAL_TABLE_BOUNDS")
    table = stream.read(entries * item.size)
    if len(table) != entries * item.size:
        raise PredicateError("RUSTUP_FORMAT_REJECTED", "UNIVERSAL_TABLE_TRUNCATED")
    for kind, _, offset, length, *_ in item.iter_unpack(table):
        if not (8 + len(table) <= offset <= size - length and length >= 32):
            raise PredicateError("RUSTUP_FORMAT_REJECTED", "UNIVERSAL_SLICE_BOUNDS")
        if kind == 0x01000007:
            stream.seek(offset)
            if stream.read(8) != b"\xcf\xfa\xed\xfe\x07\x00\x00\x01":
                raise PredicateError("RUSTUP_ARCHITECTURE_REJECTED", "UNIVERSAL_X86_HEADER_MISMATCH")
            report["architecture"] = "X86_64"
            return
    raise PredicateError("RUSTUP_ARCHITECTURE_REJECTED", "UNIVERSAL_X86_SLICE_ABSENT")


class Observer:
    def __init__(self, filesystem, home, brew, uid):
        self.fs = filesystem
        self.home = home
        self.brew = brew
        self.owners = {0, uid}
        self.kegs = {}

    def checked_path(self, path, report, *, wrapper=False):
        phase = "WRAPPER_MEMBER" if wrapper else "CANDIDATE"
        hops = "wrapperLinkHops" if wrapper else "linkHops"
        report["phase"] = phase
        for hop in range(9):
            root = next((scope for scope in (self.brew, self.home) if path.is_relative_to(scope)), None)
            if root is None:
                report.update(withinApprovedRoots=False, resolvedLocation="OUTSIDE_APPROVED")
                raise PredicateError("RUSTUP_PREFIX_REJECTED", "LINK_DESTINATION_OUTSIDE_SCOPE" if hop else "ROOT_OUTSIDE_SCOPE")
            report.update(rootClass="HOMEBREW" if root == self.brew else "HOME", withinApprovedRoots=True)
            info = self.fs.lstat(root)
            report["rootDirectory"] = stat.S_ISDIR(info.st_mode)
            trusted_entry(info, self.owners, report)
            if stat.S_ISLNK(info.st_mode):
                report["rootCanonical"] = False
                # D21 would realpath the link. Do not follow a rejected trust root.
                report["unsafeRootTargetUninspected"] = True
                raise PredicateError("RUSTUP_PREFIX_REJECTED", "NONCANONICAL_TRUST_ROOT")
            report["rootCanonical"] = True
            if not report["rootDirectory"]:
                raise PredicateError("RUSTUP_PREFIX_REJECTED", "UNEXPECTED_TRUST_ROOT_TYPE")
            current = root
            remainder = path.relative_to(root).parts
            for index, name in enumerate(remainder):
                current /= name
                try:
                    info = self.fs.lstat(current)
                except FileNotFoundError:
                    if hop:
                        raise PredicateError("RUSTUP_BROKEN_LINK", "LINK_MEMBER_MISSING") from None
                    raise
                kind = ("SYMLINK" if stat.S_ISLNK(info.st_mode) else "REGULAR" if stat.S_ISREG(info.st_mode)
                        else "DIRECTORY" if stat.S_ISDIR(info.st_mode) else "OTHER")
                if not wrapper and index == len(remainder) - 1 and report["entryType"] is None:
                    report.update(entryType=kind if hop == 0 else "INDIRECT", candidatePresent=True)
                trusted_entry(info, self.owners, report)
                if kind == "SYMLINK":
                    dest = Path(self.fs.readlink(current))
                    path = Path(os.path.normpath((current.parent / dest).joinpath(*remainder[index + 1:])))
                    report[hops] += 1
                    break
                if index != len(remainder) - 1 and kind != "DIRECTORY":
                    raise PredicateError("RUSTUP_FORMAT_REJECTED", "INTERMEDIATE_NOT_DIRECTORY")
            else:
                if path.is_relative_to(self.brew):
                    parts = path.relative_to(self.brew).parts
                    report["resolvedLocation"] = "HOMEBREW_CELLAR" if parts[:2] == ("Cellar", "rustup") else "HOMEBREW_OTHER"
                    if len(parts) not in (5, 6) or parts[:2] != ("Cellar", "rustup"):
                        report["cellarLayout"] = "UNEXPECTED"
                        raise PredicateError("RUSTUP_PREFIX_REJECTED", "UNEXPECTED_CELLAR_STRUCTURE")
                    report["kegVersionFormat"] = "VALID" if KEG_VERSION.fullmatch(parts[2]) else "INVALID"
                    if report["kegVersionFormat"] == "INVALID":
                        raise PredicateError("RUSTUP_PREFIX_REJECTED", "UNEXPECTED_KEG_VERSION")
                    report["kegVersion"] = parts[2]
                    layout = {("bin", "rustup"): "BIN_RUSTUP", ("libexec", "bin", "rustup"): "LIBEXEC_RUSTUP",
                              ("libexec", "bin", "rustup-init"): "LIBEXEC_RUSTUP_INIT"}
                    report["cellarLayout"] = layout.get(parts[3:], "UNEXPECTED")
                    if report["cellarLayout"] == "UNEXPECTED":
                        raise PredicateError("RUSTUP_PREFIX_REJECTED", "UNEXPECTED_CELLAR_MEMBER")
                    if hop and not wrapper and report["entryType"] is None:
                        report.update(entryType="INDIRECT", candidatePresent=True)
                    return path, "HOMEBREW" if hop else "HOMEBREW_CANONICAL"
                report["resolvedLocation"] = "HOME"
                if hop or path != self.home / ".cargo/bin/rustup":
                    raise PredicateError("RUSTUP_PREFIX_REJECTED", "HOME_ALIAS_OR_LAYOUT_REJECTED")
                return path, "HOME"
        raise PredicateError("RUSTUP_LINK_LIMIT", "MAXIMUM_SYMLINK_HOPS")

    def executable(self, path, report):
        report["phase"] = "EXECUTABLE"
        before = self.fs.lstat(path)
        trusted_entry(before, self.owners, report)
        if stat.S_ISLNK(before.st_mode):
            raise PredicateError("RUSTUP_FORMAT_REJECTED", "EXECUTABLE_NONCANONICAL")
        report["regularFile"] = stat.S_ISREG(before.st_mode)
        report["executablePermission"] = bool(before.st_mode & 0o111)
        if not report["regularFile"]:
            raise PredicateError("RUSTUP_FORMAT_REJECTED", "EXECUTABLE_NOT_REGULAR")
        if not report["executablePermission"]:
            raise PredicateError("RUSTUP_FORMAT_REJECTED", "EXECUTABLE_BIT_MISSING")
        if not 0 < before.st_size <= MAX_RUSTUP_BYTES:
            raise PredicateError("RUSTUP_FORMAT_REJECTED", "EXECUTABLE_SIZE_BOUNDS")
        with self.fs.read_regular(path, before) as stream:
            machine(stream, before.st_size, report)
            stream.seek(0)
            digest = file_digest(stream, "sha256").hexdigest()
            during = self.fs.fstat(stream)
        after = self.fs.lstat(path)
        report["identityStable"] = not changed(before, during, after)
        if not report["identityStable"]:
            raise PredicateError("RUSTUP_IDENTITY_CHANGED", "EXECUTABLE_CHANGED_DURING_HASH")
        return digest

    def probe(self, name, candidate):
        report = {"candidate": name, "expectedRoot": "HOME" if name == "HOME" else "HOMEBREW",
                  "candidatePresent": None, "entryType": None, "rootClass": None, "rootCanonical": None,
                  "rootDirectory": None, "withinApprovedRoots": None, "resolvedLocation": None, "cellarLayout": None,
                  "kegVersionFormat": None, "linkHops": 0, "wrapperLinkHops": 0, "wrapper": None,
                  "wrapperMember": None, "sameKegAlias": None, "regularFile": None, "ownership": None,
                  "groupWritability": None, "worldWritable": None, "executablePermission": None,
                  "machFormat": None, "architecture": None, "identityStable": None, "recheckStable": None,
                  "firstRejectingPredicate": None, "d21Eligibility": None, "phase": "CANDIDATE"}
        try:
            actual, origin = self.checked_path(candidate, report)
            if actual.is_relative_to(self.brew):
                components = actual.relative_to(self.brew).parts
                keg = self.brew.joinpath(*components[:3])
                self.kegs[name] = keg
                report["wrapper"] = False
                if components[3:] == ("bin", "rustup"):
                    report["phase"] = "WRAPPER_PROBE"
                    before = self.fs.lstat(actual)
                    if not stat.S_ISREG(before.st_mode):
                        raise PredicateError("RUSTUP_FORMAT_REJECTED", "WRAPPER_NOT_REGULAR")
                    with self.fs.read_regular(actual, before) as stream:
                        report["wrapper"] = stream.read(2) == b"#!"
                    if report["wrapper"]:
                        actual, _ = self.checked_path(keg / "libexec/bin/rustup", report, wrapper=True)
                        report["sameKegAlias"] = actual.parent == keg / "libexec/bin" and actual.name in {"rustup", "rustup-init"}
                        report["wrapperMember"] = "SAME_KEG_NATIVE_MEMBER" if report["sameKegAlias"] else "UNEXPECTED_TARGET"
                        if not report["sameKegAlias"]:
                            raise PredicateError("RUSTUP_PREFIX_REJECTED", "WRAPPER_TARGET_OUTSIDE_EXPECTED_KEG")
                        origin = "HOMEBREW_WRAPPED"
            digest = self.executable(actual, report)
            report.update(candidatePresent=True, d21Eligibility="ELIGIBLE_BY_FILE_POLICY", selectionOrigin=origin,
                          executableSha256=digest)
            try:
                second = report.copy()
                path, _ = self.checked_path(actual, second)
                report["recheckStable"] = path == actual and self.executable(path, second) == digest
            except (OSError, PredicateError):
                report["recheckStable"] = False
            if not report["recheckStable"]:
                report["recheckClassification"] = "RUSTUP_IDENTITY_CHANGED"
        except FileNotFoundError:
            if report["candidatePresent"] is None and report["phase"] == "CANDIDATE" and report["linkHops"] == 0:
                report.update(candidatePresent=False, entryType="MISSING")
            report.update(d21Eligibility="MISSING", firstRejectingPredicate="ENTRY_OR_REQUIRED_MEMBER_MISSING")
        except PredicateError as error:
            report.update(d21Eligibility=error.code, firstRejectingPredicate=error.predicate)
        except OSError as error:
            report.update(d21Eligibility="FILESYSTEM_FAILURE",
                          firstRejectingPredicate="ENTRY_INACCESSIBLE" if isinstance(error, PermissionError) else "OTHER_BOUNDED_FILESYSTEM_FAILURE")
        return report

    def formula(self):
        record = {}
        for name in ("BREW_OPT", "BREW_BIN", "HOME"):
            keg = self.kegs.get(name)
            if keg is None:
                record[name] = {"receipt": "UNOBSERVED"}
                continue
            try:
                path = keg / "INSTALL_RECEIPT.json"
                info = self.fs.lstat(path)
                trusted_entry(info, self.owners, {})
                if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 64 * 1024:
                    record[name] = {"receipt": "INVALID_FORMAT"}
                    continue
                with self.fs.read_regular(path, info) as stream:
                    raw = stream.read(65537)
                if len(raw) != info.st_size:
                    record[name] = {"receipt": "IDENTITY_CHANGED"}
                    continue
                receipt = json.loads(raw)
                source = receipt.get("source", {})
                tap = source.get("tap")
                record[name] = {"receipt": "OBSERVED", "tap": "HOMEBREW_CORE" if tap == "homebrew/core" else
                                "UNSPECIFIED" if tap is None else "OTHER",
                                "pouredFromBottle": receipt.get("poured_from_bottle") is True,
                                "versionedCellar": True}
            except FileNotFoundError:
                record[name] = {"receipt": "ABSENT"}
            except (OSError, ValueError, AttributeError):
                record[name] = {"receipt": "UNREADABLE_OR_REJECTED"}
        return record

    def observe(self):
        paths = (self.home / ".cargo/bin/rustup", self.brew / "opt/rustup/bin/rustup", self.brew / "bin/rustup")
        reports = {name: self.probe(name, path) for name, path in zip(CANDIDATES, paths, strict=True)}
        return reports, short_circuit(reports), self.formula()


def short_circuit(reports):
    """Reconstruct D21 selection order from the same three bounded probe results."""
    home = reports["HOME"]["d21Eligibility"]
    considered = ["HOME"]
    found = "HOME" if home == "ELIGIBLE_BY_FILE_POLICY" else None
    state = {"MISSING": "HOME_MISSING", "FILESYSTEM_FAILURE": "HOME_STAT_REJECTED"}.get(home, home)
    classification = "ELIGIBLE_BY_FILE_POLICY" if found else (
        "RUSTUP_HOMEBREW_MISSING" if state == "HOME_MISSING" else state)
    if not found:
        for name in CANDIDATES[1:]:
            considered.append(name)
            result = reports[name]["d21Eligibility"]
            if result == "MISSING":
                continue
            if result == "ELIGIBLE_BY_FILE_POLICY":
                found = name
                classification = result
            else:
                classification = "RUSTUP_STAT_REJECTED" if result == "FILESYSTEM_FAILURE" else result
            break
    return {"considered": considered, "selected": found, "classification": classification,
            "homeState": "HOME_VERIFIED" if found == "HOME" else state,
            "versionInvocation": "NOT_RUN", "matchesKegVersion": None, "provisioning": "NOT_RUN",
            "scopeLimited": any(reports[name].get("unsafeRootTargetUninspected", False) or
                                reports[name]["firstRejectingPredicate"] == "NONCANONICAL_ANCESTOR" for name in considered)}
