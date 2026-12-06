"""Run the frozen native Intel Memory handoff diagnostic."""

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from p14_d25_observation import CASE, RUNS, InvalidObservation, inventory, verified_observation

Q11 = "43ba2dd05c1bd20a1da202cdfbbc9b22ae53e80c"
Q11_TREE = "75b860f0c23884c0217357abad084581b739cd96"
D24 = "1d29516c592b75eaac142711f52f194b91c4f5c3"
D24_TREE = "cee270dd5f396e69c25049b81a6ce97f1b0626a5"
REF = "refs/heads/codex/v2-p14-d25-diagnostics"
REPOSITORY_ID = "1331414491"
REPOSITORY = "OmegaMc1331/agentic-software-factory"
TOTAL = 3360
JOB_MINUTES = 60
GIT = "/usr/bin/git"
TEST_PATH = "crates/factory-core/tests/memory_context.rs"
FILES = frozenset({".github/workflows/p14-d25.yml", TEST_PATH,
                   "crates/factory-core/tests/support/memory_fixture.rs",
                   "crates/factory-core/tests/support/memory_handoff_observation.rs",
                   "scripts/diagnostics/p14_d25.py", "scripts/diagnostics/p14_d25_observation.py",
                   "scripts/diagnostics/test_p14_d25.py"})
BUDGET = {"source": 60, "runner": 15, "toolchain": 300,
          "q11-build": 720, "d25-build": 720, "q11-inventory": 20, "d25-inventory": 20,
          "q11-isolated": 200, "q11-serial": 390, "q11-normal": 225, "q11-inner": 195,
          "d25-serial": 315, "cleanup": 120}
RECEIPTS = tuple(BUDGET)
SHA = re.compile(r"[a-f0-9]{40}")
RUNTIME_ENV = {"PATH", "TEMP", "TMP", "TMPDIR", "LD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH"}


def emit(row):
    print(json.dumps(row, ensure_ascii=True, separators=(",", ":"), allow_nan=False), flush=True)


@dataclass(frozen=True)
class TestExecutable:
    source: Path
    commit: str
    tree: str
    path: Path
    size: int
    sha256: str

    def evidence(self):
        return {"sourceCommit": self.commit, "sourceTree": self.tree, "bytes": self.size,
                "executableSha256": self.sha256}


def cargo_executable(raw, checkout, target):
    """Accept only the cold compiler-artifact for the reviewed source file."""
    selected, completed = [], []
    for line in raw.splitlines():
        if not line.startswith(b'{"reason"'):
            continue
        row = json.loads(line)
        if row.get("reason") == "build-finished":
            completed.append(row.get("success"))
        info = row.get("target", {})
        if (row.get("reason"), info.get("name"), info.get("kind")) != ("compiler-artifact", "memory_context", ["test"]):
            continue
        if (row.get("fresh") is not False or row.get("profile", {}).get("test") is not True
                or Path(info["src_path"]) != checkout / TEST_PATH or not row.get("executable")):
            raise InvalidObservation()
        selected.append(Path(row["executable"]))
    if len(selected) != 1 or completed != [True]:
        raise InvalidObservation()
    path = selected[0]
    if path.parent != target / "debug/deps" or not re.fullmatch(r"memory_context-[a-f0-9]{16}", path.name):
        raise InvalidObservation()
    return path


def inner_environment(env):
    return {key: value for key, value in env.items() if key in RUNTIME_ENV} | {
        "ASF_MEMORY_FIXTURE_CHILD": CASE, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
    }


def owned_agents(raw, temp, uid):
    # The unique driver-owned temp prefix is never included in the projection.
    fixture = re.compile(r".+ " + re.escape(str(temp)) +
                         r"/\.tmp[A-Za-z0-9_-]{1,32}/\.factory/memory-agent\.py (planner|worker|reviewer)")
    found = {}
    for line in raw.decode("utf-8", errors="replace").splitlines():
        pieces = line.split(None, 8)
        if len(pieces) != 9 or not fixture.fullmatch(pieces[-1]):
            continue
        pid, group, owner = map(int, pieces[:3])
        if pid <= 1 or group != pid or owner != uid or pid in found:
            raise InvalidObservation()
        found[pid] = tuple(pieces[3:])
    if len(found) > 24:
        raise InvalidObservation()
    return found


def toolchain_checkout(parent):
    workspace = Path(parent["GITHUB_WORKSPACE"])
    tool = workspace / "d24-toolchain"
    if not workspace.is_absolute() or workspace.resolve(strict=True) != workspace or ROOT != workspace / "d25-source":
        raise InvalidObservation()
    if tool.resolve(strict=True) != tool or not stat.S_ISDIR(tool.lstat().st_mode):
        raise InvalidObservation()
    env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_NO_REPLACE_OBJECTS": "1", "GIT_TERMINAL_PROMPT": "0"}

    def check(*args):
        result = subprocess.run([GIT, "-c", "core.fsmonitor=false", *args], cwd=tool, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=7, check=True)
        return result.stdout

    if (check("rev-parse", "HEAD", "HEAD^{tree}").decode("ascii").splitlines() != [D24, D24_TREE]
            or check("status", "--porcelain", "--untracked-files=all", "--ignored=matching").strip()):
        raise InvalidObservation()
    sys.path.insert(0, str(tool / "scripts/diagnostics"))
    import p14_d24
    return p14_d24


def lane_class(shared):
    class Lane(shared.Lane):
        def __init__(self, parent):
            super().__init__(parent)
            self.source = ROOT
            self.lane = "intel-memory"
            self.deadline = self.started + TOTAL
            self.head = self.tree = None
            self.git = GIT
            self.executables = {}

        def remaining(self, step, since):
            reserve = BUDGET["cleanup"] + 5 if step != "cleanup" else 0
            return max(0, min(BUDGET[step] - (time.monotonic() - since), self.deadline - time.monotonic() - reserve))

        def row(self, step, state, code, *, began=None, result=None, evidence=None):
            shared.require(step in RECEIPTS and step not in self.rows)
            row = {"kind": "receipt", "schemaVersion": 1, "lane": self.lane, "step": step,
                   "state": state, "classification": code, "exit": result.exit if result else None,
                   "seconds": round(time.monotonic() - began, 3) if began is not None else None,
                   "processCleanup": result.cleanup if result else None, "evidence": evidence}
            self.rows[step] = row
            emit(row)

        def verify_source(self, began):
            env = self.parent
            head = env.get("GITHUB_SHA", "")
            shared.require(env.get("GITHUB_REPOSITORY") == REPOSITORY and env.get("GITHUB_REPOSITORY_ID") == REPOSITORY_ID
                           and env.get("GITHUB_REF") == REF and env.get("GITHUB_EVENT_NAME") == "push"
                           and env.get("GITHUB_RUN_ATTEMPT") == "1" and SHA.fullmatch(head), "TRIGGER_REJECTED")
            path = Path(env["GITHUB_EVENT_PATH"])
            shared.require(path.stat().st_size <= 1 << 20, "TRIGGER_REJECTED")
            event = json.loads(path.read_bytes())
            shared.require(event.get("created") is True and event.get("deleted") is False
                           and event.get("ref") == REF and event.get("after") == head, "TRIGGER_REJECTED")
            identity = self.check([GIT, "rev-parse", "HEAD", "HEAD^", "HEAD^{tree}", "HEAD^^{tree}"], timeout=10).decode("ascii").splitlines()
            shared.require(len(identity) == 4 and identity[:2] == [head, Q11]
                           and SHA.fullmatch(identity[2]) and identity[3] == Q11_TREE, "SOURCE_REJECTED")
            self.head, self.tree = head, identity[2]
            self.verify_checkout(ROOT, head, self.tree, self.remaining("source", began))
            files = self.check([GIT, "diff", "--no-renames", "--name-only", Q11, head], timeout=10).decode("ascii").splitlines()
            shared.require(len(files) == len(FILES) and set(files) == FILES, "SOURCE_REJECTED")
            self.worktree = self.work / "source"
            self.check([GIT, "-c", "core.autocrlf=false", "worktree", "add", "--detach", self.worktree, Q11],
                       timeout=self.remaining("source", began), code="SOURCE_REJECTED")
            self.verify_checkout(self.worktree, Q11, Q11_TREE, self.remaining("source", began))
            return None, {"baseline": Q11, "baselineTree": Q11_TREE, "diagnostic": head, "diagnosticTree": self.tree,
                          "toolchainImplementation": D24, "toolchainImplementationTree": D24_TREE,
                          "cargoLockSha256": sha256((self.worktree / "Cargo.lock").read_bytes()).hexdigest()}

        def build(self, label, began):
            baseline = label == "q11"
            checkout, commit, tree = (self.worktree, Q11, Q11_TREE) if baseline else (ROOT, self.head, self.tree)
            self.verify_checkout(checkout, commit, tree, self.remaining(f"{label}-build", began))
            target = self.work / f"target-{label}"
            target.mkdir()
            env = self.env | {"CARGO_TARGET_DIR": str(target)}
            args = self.cargo_command(["cargo", "test", "--locked", "-p", "factory-core", "--test", "memory_context",
                                       "-j", "1", "--no-run", "--message-format=json"], env=env)
            result, raw = self.command(args, cwd=checkout, env=env, timeout=self.remaining(f"{label}-build", began))
            evidence = {"sourceCommit": commit, "sourceTree": tree, "target": self.target,
                        "mode": "unmodified" if baseline else "test-observation", "cargoSha256": self.compiler_sha256["cargo"]}
            if result.exit or result.problem:
                return result, evidence
            try:
                binary = cargo_executable(raw, checkout, target)
                digest = shared.digest(binary, self.target)
            except (InvalidObservation, shared.Rejected, OSError, ValueError, TypeError, KeyError) as error:
                raise shared.Rejected("TEST_EXECUTABLE_REJECTED", evidence, result=result) from error
            image = TestExecutable(checkout, commit, tree, binary, binary.stat().st_size, digest)
            if any(other.sha256 == digest or other.path == binary for other in self.executables.values()):
                raise shared.Rejected("SOURCE_EXECUTABLE_COLLISION", evidence, result=result)
            self.executables[label] = image
            return result, evidence | image.evidence()

        def recheck(self, image):
            shared.require(shared.digest(image.path, self.target) == image.sha256 and image.path.stat().st_size == image.size,
                           "SOURCE_EXECUTABLE_MISMATCH")

        def discover_inventory(self, label, began):
            image = self.executables[label]
            self.recheck(image)
            result, raw = self.command([image.path, "--list", "--format", "terse"], cwd=image.source,
                                       timeout=self.remaining(f"{label}-inventory", began))
            if result.exit or result.problem:
                return result, image.evidence()
            try:
                return result, image.evidence() | {"cases": inventory(raw), "host": self.target}
            except InvalidObservation:
                raise shared.Rejected("TEST_INVENTORY_REJECTED", image.evidence(), result=result) from None

        def cleanup_agents(self, temp, step, began):
            def sample():
                result, raw = self.command(["/bin/ps", "-ww", "-axo", "pid=,pgid=,uid=,lstart=,command="],
                                           timeout=min(3, self.remaining(step, began)))
                if result.exit or result.problem:
                    raise InvalidObservation()
                return owned_agents(raw, temp, os.getuid())

            first = sample()
            if first:
                second = sample()
                for pid, identity in first.items():
                    if second.get(pid) == identity:
                        try:
                            os.killpg(pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                until = time.monotonic() + min(2, self.remaining(step, began))
                while sample() and time.monotonic() < until:
                    time.sleep(0.05)
            return {"escapedOwnedWorkersObserved": len(first), "ownedAgentGroupsAbsent": not sample() if first else True}

        def run_case(self, name, began):
            label = "d25" if name == "d25-serial" else "q11"
            image = self.executables[label]
            mode, args, expected = RUNS[name]
            evidence = image.evidence() | {"sourceMode": mode, "expectedExecuted": len(expected), "cases": sorted(expected),
                                           "directInner": name == "q11-inner"}
            temp = self.work / "tmp" / name
            temp.mkdir()
            env = self.env | {"TEMP": str(temp), "TMP": str(temp), "TMPDIR": str(temp)}
            if name == "q11-inner":
                env = inner_environment(env)
            self.recheck(image)
            result, raw = self.command([image.path, *args], cwd=image.source, env=env,
                                       timeout=max(0, self.remaining(name, began) - 12))
            try:
                cleanup = self.cleanup_agents(temp, name, began)
            except (InvalidObservation, OSError, ValueError):
                cleanup = {"ownedAgentGroupsAbsent": None, "escapedOwnedWorkersObserved": None}
            evidence["cleanup"] = cleanup
            evidence["fixtureScratchEntries"] = sum(1 for _ in temp.iterdir())
            if result.problem:
                return result, evidence
            try:
                evidence.update(verified_observation(raw, name, result.exit))
            except InvalidObservation:
                raise shared.Rejected("TEST_RECEIPT_REJECTED", evidence, result=result) from None
            if not cleanup["ownedAgentGroupsAbsent"]:
                raise shared.Rejected("OWNED_AGENT_CLEANUP_UNVERIFIED", evidence, result=result)
            if evidence["failed"] or evidence["ignored"]:
                raise shared.Rejected("TEST_FAILURE" if evidence["failed"] else "TEST_INVENTORY_INCOMPLETE", evidence, result=result)
            if evidence["fixtureScratchEntries"] or cleanup["escapedOwnedWorkersObserved"]:
                raise shared.Rejected("FIXTURE_CLEANUP_INCOMPLETE", evidence, result=result)
            return result, evidence

        def cleanup(self, began):
            if self.workspace is None:
                return None, {"workspaceCreated": False}
            work = self.workspace
            detail = {"workspaceCreated": True, "ownedWorkspaceRemoved": False,
                      "worktreeRegistrationRemoved": False, "controlRemoved": False}
            work.verify()
            shared.require(self.work == work.root and (self.worktree is None or self.worktree == work.root / "source"),
                           "CLEANUP_INVALID_OWNERSHIP")
            env = self.env | dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(work.control))

            def registered():
                raw = self.check([GIT, "worktree", "list", "--porcelain", "-z"], cwd=ROOT, env=env,
                                 timeout=min(5, self.remaining("cleanup", began)))
                found = [record.split(b"\0")[1:] for record in raw.split(b"\0\0")
                         if record.startswith(b"worktree ") and Path(os.fsdecode(record.split(b"\0")[0][9:])) == self.worktree]
                shared.require(not found or found == [[b"HEAD " + Q11.encode(), b"detached"]], "CLEANUP_INVALID_OWNERSHIP")
                return bool(found)

            had_registration = self.worktree is not None and registered()
            limit = self.remaining("cleanup", began) - 17
            result, raw = self.command([sys.executable, "-I", "-B", shared.ROOT / "scripts/diagnostics/p14_d24_cleanup.py",
                                        work.parent, work.anchor, json.dumps(work.identity), str(max(0, limit - 2))],
                                       cwd=ROOT, env=env, capture_dir=work.control, timeout=limit)
            if result.exit or result.problem or len(raw) > 4096:
                raise shared.Rejected("CLEANUP_WORKSPACE_FAILURE", detail, result=result)
            if json.loads(raw).get("classification") != "CLEANUP_COMPLETE" or shared.present(work.root) is not None:
                raise shared.Rejected("CLEANUP_WORKSPACE_FAILURE", detail, result=result)
            detail["ownedWorkspaceRemoved"] = True
            if had_registration:
                self.check([GIT, "worktree", "remove", "--force", self.worktree], cwd=ROOT, env=env,
                           timeout=min(8, self.remaining("cleanup", began)), code="CLEANUP_WORKTREE_REGISTRATION_FAILURE")
                shared.require(not registered(), "CLEANUP_WORKTREE_REGISTRATION_FAILURE")
            detail["worktreeRegistrationRemoved"] = self.worktree is not None
            work.verify(remaining=True)
            work.control.rmdir()
            work.anchor.rmdir()
            detail["controlRemoved"] = shared.present(work.anchor) is None
            shared.require(detail["controlRemoved"], "CLEANUP_WORKSPACE_FAILURE")
            return result, detail

    return Lane


def schedule(lane, shared):
    lane.step("source", lane.verify_source)
    lane.step("runner", lambda _: (None, shared.runner_identity(lane.parent)), depends=("source",))
    lane.step("toolchain", lane.prepare_toolchain, depends=("runner", "source"))
    for label in ("q11", "d25"):
        lane.step(label + "-build", lambda began: lane.build(label, began), depends=("toolchain",))
        lane.step(label + "-inventory", lambda began: lane.discover_inventory(label, began), depends=(label + "-build",))
    for step in RUNS:
        parent = "d25" if step == "d25-serial" else "q11"
        lane.step(step, lambda began: lane.run_case(step, began), depends=(parent + "-inventory",))


def main(parent):
    started = time.monotonic()
    lane = None
    try:
        shared = toolchain_checkout(parent)
        lane = lane_class(shared)(parent)
        lane.workspace = shared.Workspace.create(Path(parent["RUNNER_TEMP"]).resolve(strict=True))
        lane.work = lane.workspace.root
        temp = lane.work / "tmp"
        temp.mkdir()
        lane.env.update(TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp), PYTHONDONTWRITEBYTECODE="1")
        schedule(lane, shared)
    except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.SubprocessError):
        if lane is not None and "source" not in lane.rows:
            lane.row("source", "FAIL", "SETUP_REJECTED")
    finally:
        if lane is not None:
            for step in RECEIPTS[:-1]:
                if step not in lane.rows:
                    lane.row(step, "BLOCKED", "NOT_REACHED")
            lane.step("cleanup", lane.cleanup)
    if lane is None:
        for step in RECEIPTS:
            emit({"kind": "receipt", "schemaVersion": 1, "lane": "intel-memory", "step": step,
                  "state": "FAIL" if step == "source" else "BLOCKED", "classification": "PINNED_SUPPORT_REJECTED" if step == "source" else "NOT_REACHED",
                  "exit": None, "seconds": None, "processCleanup": None, "evidence": None})
        counts = {"PASS": 0, "FAIL": 1, "BLOCKED": len(RECEIPTS) - 1}
    else:
        counts = {state: sum(row["state"] == state for row in lane.rows.values()) for state in ("PASS", "FAIL", "BLOCKED")}
    success = counts["PASS"] == len(RECEIPTS)
    emit({"kind": "aggregate", "schemaVersion": 1, "lane": "intel-memory", "counts": counts,
          "seconds": round(time.monotonic() - started, 3), "state": "PASS" if success else "FAIL"})
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main(os.environ))
