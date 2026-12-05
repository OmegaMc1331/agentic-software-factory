"""D22 observation-only Intel provenance campaign."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import platform
import re
import signal
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from p14_d22_policy import CANDIDATES, NoFollowFilesystem, Observer, short_circuit


PARENT = "cbc2858d100ccc7ea387432ad3c5b0f397b8af8b"
LEGACY = "337b8706340acfcd3655d9948ea9c8624958819b"
REF = "refs/heads/codex/v2-p14-d22-diagnostics"
REPOSITORY = "OmegaMc1331/agentic-software-factory"
REPOSITORY_ID = "1331414491"
DRIVER_SECONDS = 180
LIMITS = {"source": 20, "runner": 5, "HOME": 35, "BREW_OPT": 35, "BREW_BIN": 35,
          "d21-order": 2, "formula-metadata": 10}
RECEIPTS = tuple(LIMITS)
HEX = re.compile(r"[0-9a-f]{40}")
PORTABLE = re.compile(r"[a-zA-Z0-9._-]{1,60}")


class ObservationDeadline(RuntimeError):
    pass


class Rejected(ValueError):
    pass


@contextmanager
def timeout(seconds):
    if seconds <= 0:
        raise ObservationDeadline

    def expired(_signum, _frame):
        raise ObservationDeadline

    old = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def emit(value):
    print(json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False), flush=True)


def source(env):
    head = env.get("GITHUB_SHA", "")
    if not (env.get("GITHUB_REPOSITORY") == REPOSITORY and env.get("GITHUB_REPOSITORY_ID") == REPOSITORY_ID and
            env.get("GITHUB_EVENT_NAME") == "push" and env.get("GITHUB_RUN_ATTEMPT") == "1" and
            env.get("GITHUB_REF") == REF and HEX.fullmatch(head)):
        raise Rejected("TRIGGER_REJECTED")
    event_path = Path(env["GITHUB_EVENT_PATH"])
    with event_path.open("rb") as stream:
        raw = stream.read((1 << 20) + 1)
    if len(raw) > 1 << 20:
        raise Rejected("TRIGGER_REJECTED")
    event = json.loads(raw)
    if not (event.get("created") is True and event.get("deleted") is False and
            event.get("ref") == REF and event.get("after") == head):
        raise Rejected("TRIGGER_REJECTED")
    sanitized = {key: value for key, value in env.items() if not key.upper().startswith(("GIT_", "PYTHON"))}
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GH_ENTERPRISE_TOKEN"):
        sanitized.pop(key, None)

    def git(*args):
        return subprocess.check_output(["/usr/bin/git", "--no-replace-objects", *args], cwd=ROOT, env=sanitized,
                                       timeout=8, stderr=subprocess.PIPE)

    values = git("rev-parse", "HEAD", "HEAD^", "HEAD^{tree}", "HEAD^^{tree}").decode("ascii").splitlines()
    if len(values) != 4 or values[:2] != [head, PARENT] or not all(HEX.fullmatch(value) for value in values):
        raise Rejected("SOURCE_REJECTED")
    if git("status", "--porcelain", "--untracked-files=normal").strip():
        raise Rejected("SOURCE_REJECTED")
    return {"diagnostic": head, "candidate": PARENT, "legacyDiagnostic": LEGACY, "diagnosticTree": values[2],
            "candidateTree": values[3], "attempt": 1, "event": "push"}


def runner(env):
    if (platform.system(), platform.machine(), env.get("RUNNER_ENVIRONMENT")) != ("Darwin", "x86_64", "github-hosted"):
        raise Rejected("RUNNER_REJECTED")
    version = platform.mac_ver()[0]
    if not re.fullmatch(r"15(?:\.[0-9]{1,3}){1,2}", version):
        raise Rejected("RUNNER_REJECTED")
    return {"architecture": "x86_64", "osVersion": version, "python": platform.python_version(),
            "runner": "macos-15-intel",
            **{key: env[key] for key in ("ImageOS", "ImageVersion", "RUNNER_VERSION") if PORTABLE.fullmatch(env.get(key, ""))}}


def campaign(read_source, read_runner, observer_factory, *, clock=timeout, publish=emit):
    started = time.monotonic()
    rows = {}

    def step(name, observe, *, depends=()):
        missing = [key for key in depends if rows[key]["state"] != "PASS"]
        details = None
        if missing:
            state, category, details, seconds = "BLOCKED", "PREREQUISITE_FAILED", {"prerequisites": missing}, None
        else:
            before = time.monotonic()
            try:
                with clock(min(LIMITS[name], started + DRIVER_SECONDS - before)):
                    details = observe()
                state, category = "PASS", "OBSERVED"
            except ObservationDeadline:
                state, category = "FAIL", "OBSERVATION_TIMEOUT"
            except Rejected as error:
                state, category = "FAIL", str(error)
            except (OSError, ValueError, UnicodeError, KeyError, subprocess.SubprocessError):
                state, category = "FAIL", "OBSERVATION_ERROR"
            seconds = round(time.monotonic() - before, 3)
        row = {"kind": "receipt", "schemaVersion": 1, "step": name, "state": state,
               "classification": category, "seconds": seconds, "evidence": details}
        rows[name] = row
        publish(row)

    step("source", read_source)
    step("runner", read_runner, depends=("source",))
    observer = None

    def examiner():
        nonlocal observer
        if observer is None:
            observer = observer_factory()
        return observer

    def candidate(index, name):
        inspector = examiner()
        paths = (inspector.home / ".cargo/bin/rustup", inspector.brew / "opt/rustup/bin/rustup", inspector.brew / "bin/rustup")
        return inspector.probe(name, paths[index])

    for index, name in enumerate(CANDIDATES):
        step(name, lambda: candidate(index, name), depends=("source", "runner"))
    step("d21-order", lambda: short_circuit({name: rows[name]["evidence"] for name in CANDIDATES}), depends=CANDIDATES)
    step("formula-metadata", lambda: examiner().formula(), depends=("source", "runner"))
    counts = {state: sum(row["state"] == state for row in rows.values()) for state in ("PASS", "FAIL", "BLOCKED")}
    success = counts["PASS"] == len(RECEIPTS)
    publish({"kind": "aggregate", "schemaVersion": 1, "state": "PASS" if success else "FAIL", "counts": counts,
             "rustupInvocation": "NOT_RUN", "provisioning": "NOT_RUN", "compilation": "NOT_RUN"})
    return int(not success)


def main():
    env = dict(os.environ)
    return campaign(lambda: source(env), lambda: runner(env),
                    lambda: Observer(NoFollowFilesystem(), Path.home(), Path("/usr/local"), os.geteuid()))


if __name__ == "__main__":
    raise SystemExit(main())
