"""Delete only driver-created workspace trees and report bounded cleanup evidence."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import time


WORKSPACE_NAME = re.compile(r"asf-d21-[a-z0-9_]{8}")
FILE_ATTRIBUTE_READONLY = 0x1
FILE_ATTRIBUTE_DIRECTORY = 0x10
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
FILE_READ_ATTRIBUTES = 0x80
DELETE = 0x10000
FILE_SHARE_READ_WRITE = 0x3
OPEN_EXISTING = 3
FILE_DISPOSITION_INFO_EX = 21
FILE_DISPOSITION_DELETE_POSIX = 0x3
FILE_DISPOSITION_IGNORE_READONLY = 0x10
INVALID_HANDLE = ctypes.c_void_p(-1).value
ABSENT = {2, 3}
SHARING = {32, 33}
ACCESS = {5}
MAX_ENTRIES = 250_000
MAX_DEPTH = 96
RESULTS = {
    "CLEANUP_COMPLETE", "CLEANUP_INVALID_OWNERSHIP", "CLEANUP_PATH_CONTAINMENT_REJECTED",
    "CLEANUP_UNSAFE_REPARSE", "CLEANUP_READ_ONLY", "CLEANUP_SHARING_VIOLATION",
    "CLEANUP_ACCESS_DENIED", "CLEANUP_FILESYSTEM_ERROR", "CLEANUP_TIMEOUT",
    "CLEANUP_REMAINING_WORKSPACE", "CLEANUP_TREE_LIMIT",
}
COUNTS = {"files", "directories", "readOnlyRemoved", "hardLinksUnlinked", "alreadyAbsent", "sharingRetries",
          "accessRetries"}


class CleanupError(ValueError):
    def __init__(self, code, number=None):
        self.code = code
        self.number = number


def present(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT)


def directory_id(path):
    info = path.lstat()
    if is_link(info):
        raise CleanupError("CLEANUP_UNSAFE_REPARSE")
    if not stat.S_ISDIR(info.st_mode) or not info.st_ino:
        raise CleanupError("CLEANUP_INVALID_OWNERSHIP")
    return info.st_dev, info.st_ino


@dataclass(frozen=True)
class Workspace:
    parent: Path
    anchor: Path
    identity: dict

    @classmethod
    def create(cls, temp):
        parent = temp.resolve(strict=True)
        anchor = Path(tempfile.mkdtemp(prefix="asf-d21-", dir=parent))
        workspace = anchor / "workspace"
        control = anchor / "control"
        workspace.mkdir()
        control.mkdir()
        return cls(parent, anchor, {key: directory_id(path) for key, path in (
            ("parent", parent), ("anchor", anchor), ("workspace", workspace), ("control", control))})

    @property
    def root(self):
        return self.anchor / "workspace"

    @property
    def control(self):
        return self.anchor / "control"

    def verify(self, *, remaining=False):
        if self.anchor.parent != self.parent or not self.parent.is_absolute() or not WORKSPACE_NAME.fullmatch(self.anchor.name):
            raise CleanupError("CLEANUP_PATH_CONTAINMENT_REJECTED")
        for key, path in (("parent", self.parent), ("anchor", self.anchor), ("control", self.control)):
            if directory_id(path) != tuple(self.identity[key]) or path.resolve(strict=True) != path:
                raise CleanupError("CLEANUP_INVALID_OWNERSHIP")
        if remaining and present(self.root) is None:
            return
        if directory_id(self.root) != tuple(self.identity["workspace"]) or self.root.resolve(strict=True) != self.root:
            raise CleanupError("CLEANUP_INVALID_OWNERSHIP")


class FileInformation(ctypes.Structure):
    _fields_ = [
        ("attributes", wintypes.DWORD),
        ("created", wintypes.FILETIME),
        ("accessed", wintypes.FILETIME),
        ("modified", wintypes.FILETIME),
        ("volume", wintypes.DWORD),
        ("size_high", wintypes.DWORD),
        ("size_low", wintypes.DWORD),
        ("links", wintypes.DWORD),
        ("file_high", wintypes.DWORD),
        ("file_low", wintypes.DWORD),
    ]


class WindowsTree:
    def __init__(self, deadline):
        self.deadline = deadline
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        api.CreateFileW.restype = wintypes.HANDLE
        api.GetFileInformationByHandle.argtypes = (wintypes.HANDLE, ctypes.POINTER(FileInformation))
        api.GetFileInformationByHandle.restype = wintypes.BOOL
        api.SetFileInformationByHandle.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        api.SetFileInformationByHandle.restype = wintypes.BOOL
        api.CloseHandle.argtypes = (wintypes.HANDLE,)
        api.CloseHandle.restype = wintypes.BOOL
        self.api = api
        self.counts = dict.fromkeys(sorted(COUNTS), 0)
        self.visited = 0

    def bounded(self):
        if time.monotonic() >= self.deadline:
            raise CleanupError("CLEANUP_TIMEOUT")

    def try_io(self, action, *, false=0, readonly=False):
        for delay in (0.0, 0.05, 0.15, 0.3, 0.5):
            self.bounded()
            if delay:
                if time.monotonic() + delay >= self.deadline:
                    raise CleanupError("CLEANUP_TIMEOUT")
                time.sleep(delay)
            result = action()
            if result != false:
                return result
            number = ctypes.get_last_error()
            if number in ABSENT:
                self.counts["alreadyAbsent"] += 1
                return None
            if number in SHARING:
                code, metric = "CLEANUP_SHARING_VIOLATION", "sharingRetries"
            elif number in ACCESS:
                code, metric = ("CLEANUP_READ_ONLY" if readonly else "CLEANUP_ACCESS_DENIED"), "accessRetries"
            else:
                raise CleanupError("CLEANUP_FILESYSTEM_ERROR", number)
            if delay == 0.5:
                raise CleanupError(code, number)
            self.counts[metric] += 1

    @contextmanager
    def pinned(self, path, *, delete=True, absence_ok=True):
        flags = FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS
        native = "\\\\?\\" + str(path)
        access = FILE_READ_ATTRIBUTES | (DELETE if delete else 0)
        handle = self.try_io(lambda: self.api.CreateFileW(native, access, FILE_SHARE_READ_WRITE, None,
                                                           OPEN_EXISTING, flags, None), false=INVALID_HANDLE)
        if handle is None:
            if not absence_ok:
                raise CleanupError("CLEANUP_INVALID_OWNERSHIP")
            yield None, None
            return
        try:
            info = FileInformation()
            if not self.api.GetFileInformationByHandle(handle, ctypes.byref(info)):
                raise CleanupError("CLEANUP_FILESYSTEM_ERROR", ctypes.get_last_error())
            if info.attributes & FILE_ATTRIBUTE_REPARSE_POINT:
                raise CleanupError("CLEANUP_UNSAFE_REPARSE")
            yield handle, info
        finally:
            self.api.CloseHandle(handle)

    def remove(self, path, handle, info, depth):
        self.bounded()
        self.visited += 1
        if depth > MAX_DEPTH or self.visited > MAX_ENTRIES:
            raise CleanupError("CLEANUP_TREE_LIMIT")
        directory = bool(info.attributes & FILE_ATTRIBUTE_DIRECTORY)
        if directory:
            with os.scandir("\\\\?\\" + str(path)) as iterator:
                for child in iterator:
                    member = path / child.name
                    if member.parent != path:
                        raise CleanupError("CLEANUP_PATH_CONTAINMENT_REJECTED")
                    with self.pinned(member) as (child_handle, child_info):
                        if child_handle is not None:
                            self.remove(member, child_handle, child_info, depth + 1)
        readonly = bool(info.attributes & FILE_ATTRIBUTE_READONLY)
        # Delete by the checked handle. The I/O flag leaves shared file
        # attributes intact. Hard-link deletion removes this name only.
        disposition = wintypes.DWORD(FILE_DISPOSITION_DELETE_POSIX |
                                     (FILE_DISPOSITION_IGNORE_READONLY if readonly else 0))
        removed = self.try_io(lambda: self.api.SetFileInformationByHandle(
            handle, FILE_DISPOSITION_INFO_EX, ctypes.byref(disposition), ctypes.sizeof(disposition)), readonly=readonly)
        if removed:
            self.counts["directories" if directory else "files"] += 1
            self.counts["readOnlyRemoved"] += int(readonly)
            self.counts["hardLinksUnlinked"] += int(not directory and info.links > 1)


def remove_workspace(work, seconds):
    began = time.monotonic()
    code = "CLEANUP_COMPLETE"
    number = None
    counts = {}
    try:
        work.verify()
        if os.name == "nt":
            # The anchor, workspace and each traversed directory are held open
            # without delete sharing. A leaf handle is never opened through its
            # own reparse point, and removal uses that same handle.
            if work.anchor.drive.startswith("\\"):
                raise CleanupError("CLEANUP_PATH_CONTAINMENT_REJECTED")
            tree = WindowsTree(began + seconds)
            counts = tree.counts
            with tree.pinned(work.parent, delete=False, absence_ok=False), tree.pinned(
                    work.anchor, delete=False, absence_ok=False):
                with tree.pinned(work.root, absence_ok=False) as (handle, info):
                    work.verify()
                    tree.remove(work.root, handle, info, 0)
        else:
            if seconds <= 0 or not shutil.rmtree.avoids_symlink_attacks:
                raise CleanupError("CLEANUP_TIMEOUT" if seconds <= 0 else "CLEANUP_PATH_CONTAINMENT_REJECTED")
            shutil.rmtree(work.root)
        if present(work.root) is not None:
            raise CleanupError("CLEANUP_REMAINING_WORKSPACE")
    except CleanupError as error:
        code, number = error.code, error.number
    except FileNotFoundError:
        code = "CLEANUP_INVALID_OWNERSHIP"
    except OSError as error:
        code, number = "CLEANUP_FILESYSTEM_ERROR", getattr(error, "winerror", None) or error.errno
    return {"classification": code, "numericError": number, "seconds": round(time.monotonic() - began, 3),
            "counts": counts, "ownedWorkspaceRemoved": code == "CLEANUP_COMPLETE"}


if __name__ == "__main__":
    parent, anchor, identity, timeout = sys.argv[1:]
    current = Workspace(Path(parent), Path(anchor), json.loads(identity))
    result = remove_workspace(current, float(timeout))
    print(json.dumps(result, separators=(",", ":"), allow_nan=False))
    raise SystemExit(0 if result["ownedWorkspaceRemoved"] else 1)
