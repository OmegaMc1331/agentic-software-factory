"""Stage only the runner's proven native Linux Cargo output for diagnostics."""

from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
import os
from pathlib import Path
import stat
import sys

from ci_privacy import JSON_LIMIT, MEMBER_LIMIT, SHA256, PrivacyError, bounded_read, digest, is_link, parse, screen
from package import verify_machine
from run import MODES


LINUX = "x86_64-unknown-linux-gnu"
PROFILE = "release with LTO"


class Failure(StrEnum):
    BUILD_RECEIPT = "BUILD_RECEIPT"
    SOURCE_IDENTITY = "SOURCE_IDENTITY"
    SOURCE_LOCATION = "SOURCE_LOCATION"
    SOURCE_TYPE = "SOURCE_TYPE"
    SOURCE_SIZE = "SOURCE_SIZE"
    SOURCE_CHANGED = "SOURCE_CHANGED"
    DIGEST_MISMATCH = "DIGEST_MISMATCH"
    DESTINATION = "DESTINATION"
    EXECUTABLE = "EXECUTABLE"
    STAGED_PRIVACY = "STAGED_PRIVACY"


class StagingError(PrivacyError):
    def __init__(self, category: Failure):
        self.category = category
        super().__init__("Diagnostic binary rejected")


@dataclass(frozen=True)
class StagedBinary:
    path: Path
    identity: dict


@contextmanager
def directory_fd(path):
    if sys.platform != "linux" or not path.is_absolute() or ".." in path.parts:
        raise OSError("Unsupported diagnostic directory")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    handle = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            child = os.open(component, flags, dir_fd=handle)
            os.close(handle)
            handle = child
        yield handle
    finally:
        os.close(handle)


def signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def read_output(expected, size):
    try:
        with directory_fd(expected.parent) as parent:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
            with os.fdopen(os.open(expected.name, flags, dir_fd=parent), "rb") as output:
                initial = os.fstat(output.fileno())
                if not stat.S_ISREG(initial.st_mode) or is_link(initial) or not initial.st_mode & stat.S_IXUSR:
                    raise StagingError(Failure.SOURCE_TYPE)
                if initial.st_size != size:
                    raise StagingError(Failure.SOURCE_SIZE)
                data = output.read(size + 1)
                final = os.fstat(output.fileno())
                current = os.stat(expected.name, dir_fd=parent, follow_symlinks=False)
                if (len(data) != size or signature(initial) != signature(final)
                        or signature(final) != signature(current)):
                    raise StagingError(Failure.SOURCE_CHANGED)
                return initial, data
    except OSError as error:
        raise StagingError(Failure.SOURCE_LOCATION) from error


def read_receipt(receipt, source, fingerprint, expected):
    try:
        result = parse(bounded_read(receipt, JSON_LIMIT))
        commands = result["commands"]
        binary = result["binary"]
        if (type(result["schemaVersion"]) is not int or result["schemaVersion"] != 1 or result["testId"] != "build"
                or result["result"] != "PASS" or result["sourceUnchanged"] is not True
                or len(commands) != 1 or commands[0]["argv"] != MODES["build"][0]
                or type(commands[0]["exit"]) is not int or commands[0]["exit"] != 0
                or commands[0]["captureProblem"] is not None or binary["profile"] != PROFILE):
            raise StagingError(Failure.BUILD_RECEIPT)
        if (result["sourceCommit"] != source or result["sourceFingerprint"] != fingerprint
                or result["finalSourceFingerprint"] != fingerprint or not SHA256.fullmatch(fingerprint)):
            raise StagingError(Failure.SOURCE_IDENTITY)
        if binary["path"] != str(expected):
            raise StagingError(Failure.SOURCE_LOCATION)
        size, wanted = binary["bytes"], binary["sha256"]
        if type(size) is not int or not 0 < size <= MEMBER_LIMIT:
            raise StagingError(Failure.SOURCE_SIZE)
        if not SHA256.fullmatch(wanted):
            raise StagingError(Failure.BUILD_RECEIPT)
        return size, wanted
    except StagingError:
        raise
    except (OSError, ValueError, TypeError, KeyError, IndexError) as error:
        raise StagingError(Failure.BUILD_RECEIPT) from error


def stage(root, receipt, source, fingerprint, directory):
    # A matching digest alone does not authorize an arbitrary path.
    expected = root / "target" / "release" / "factory"
    size, wanted = read_receipt(receipt, source, fingerprint, expected)
    original, data = read_output(expected, size)
    if digest(data) != wanted:
        raise StagingError(Failure.DIGEST_MISMATCH)
    try:
        verify_machine(data, LINUX)
    except ValueError as error:
        raise StagingError(Failure.EXECUTABLE) from error

    destination = directory / "factory"
    try:
        with directory_fd(directory) as parent:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
            with os.fdopen(os.open(destination.name, flags, 0o600, dir_fd=parent), "wb") as writer:
                writer.write(data)
                writer.flush()
                os.fchmod(writer.fileno(), 0o500)
                staged = os.fstat(writer.fileno())
            if ((staged.st_dev, staged.st_ino) == (original.st_dev, original.st_ino)
                    or staged.st_nlink != 1 or stat.S_IMODE(staged.st_mode) != 0o500
                    or signature(staged) != signature(os.stat(destination.name, dir_fd=parent, follow_symlinks=False))
                    or digest(bounded_read(destination)) != wanted):
                raise StagingError(Failure.DESTINATION)
    except (OSError, PrivacyError) as error:
        raise StagingError(Failure.DESTINATION) from error
    try:
        screen(data, binary=True)
    except PrivacyError as error:
        raise StagingError(Failure.STAGED_PRIVACY) from error
    return StagedBinary(destination, {
        "sha256": wanted, "bytes": size, "dev": str(staged.st_dev), "ino": str(staged.st_ino),
    })
