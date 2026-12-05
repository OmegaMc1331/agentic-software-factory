"""Delete only driver-created workspace trees and report bounded cleanup evidence."""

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


WORKSPACE_NAME = re.compile(r"asf-d23-[a-z0-9_]{8}")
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
    return stat.S_ISLNK(info.st_mode)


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
        anchor = Path(tempfile.mkdtemp(prefix="asf-d23-", dir=parent))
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


def remove_workspace(work, seconds):
    began = time.monotonic()
    code = "CLEANUP_COMPLETE"
    number = None
    counts = {}
    try:
        work.verify()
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
