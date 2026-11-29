"""Execute the two native D11 lanes with bounded, source-bound evidence."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/v2_p14"))
from ci_artifacts import directory
from ci_capture import MAX_LOG, capture, child_environment
from ci_privacy import JSON_LIMIT, MEMBER_LIMIT, OID, PrivacyError, bounded_read, is_link, parse
from ci_rust import (
    ANSI, CHECKPOINT, CHECKPOINTS, DETAIL, ISOLATION_DENIALS, ISOLATION_STATUSES, ISOLATION_SUCCESS,
    ISOLATION_TEST, POWERSHELL_SUCCESS, POWERSHELL_TEST, RESULT, SUITE_START, TEST_OUTPUT,
    approved_observation, declared_tests, unit_tests,
)
from package import verify_machine
from run import MODES

PRODUCT = "5ce8420e90860d1a781efd51769d0e12394865ed"
REF = "refs/heads/codex/v2-p14-d11-diagnostics"
REPOSITORY_ID = "1331414491"
WORKFLOW = ".github/workflows/p14-d11.yml"
ADDED = (WORKFLOW, "scripts/diagnostics/p14_d11.py", "scripts/diagnostics/p14_d11_coverage.test.mjs",
         "scripts/diagnostics/test_p14_d11.py")
FROZEN = ("Cargo.lock", "apps/dashboard/package-lock.json", "rust-toolchain.toml", ".node-version")
TARGETS = {"windows": "x86_64-pc-windows-msvc", "intel": "x86_64-apple-darwin"}
DEADLINES = {"windows": 54 * 60, "intel": 204 * 60}
ERRORS = {"INTERRUPTED", "OUTPUT_LIMIT", "SCREENING_ERROR", "TIMEOUT"}
ROWS = re.compile(rb"test ([a-zA-Z_][a-zA-Z_0-9:]*) \.\.\. (ok|FAILED|ignored)(?:, .*)?")
SHA256 = re.compile(r"[0-9a-f]{64}")
PS_SENTINEL = "ASF_R11_POWERSHELL_SYNTHETIC_TOKEN"


@dataclass(frozen=True)
class Suite:
    package: str
    target: str
    kind: str = "test"

    @property
    def source(self):
        return ROOT / "crates" / self.package / ("src/lib.rs" if self.kind == "lib" else f"tests/{self.target}.rs")

    @property
    def identity(self):
        return f"{self.package}/{self.target}"


@dataclass(frozen=True)
class Case:
    step: str
    suite: Suite
    selector: str | None = None
    serial: bool = False
    contention: bool = False
    inherited_git: bool = False

    def execute(self, lane, executable):
        return lane.case(self.step, self.suite, executable, selector=self.selector, serial=self.serial,
                         contention=self.contention, inherited_git=self.inherited_git)


SERVICES = Suite(*POWERSHELL_TEST[:2])
STREAM = Suite("factory-ide", "terminal_stream")
RUNTIME = Suite("factory-runtime", "factory_runtime", "lib")
SUPERVISION = Suite("factory-proc", "factory_proc", "lib")
MULTI = Suite(*ISOLATION_TEST[:2])
PREFIX = (Suite("factory-api", "factory_api", "lib"), *(Suite("factory-api", name) for name in (
    "agent_profiles", "api", "config_concurrency", "conversations", "files", "github_api",
    "ide", "lifecycle", "mcp_api", "memory",
)))
CMD = "native_development_terminal_io_resize_reconnect_and_cleanup"
NATIVE_RUNTIME = ("tests::interactive_session_has_a_real_terminal_and_persists_its_mode",
                  "tests::terminal_snapshot_and_live_output_do_not_overlap")
OWNED_TREE = ("tests::cancellation_terminates_the_tree_and_reports_cancelled",
              "tests::descendants_are_terminated_with_the_tree")
IGNORED_SERVICES = frozenset((
    "controlled_protocol_cancellation_crash_bounds_and_server_requests",
    "real_typescript_lsp", "real_python_lsp", "real_rust_lsp", "real_python_dap",
    "real_javascript_dap", "real_rust_dap", "real_multi_project_language_and_debug_isolation",
))
WINDOWS_REPEATS = ("fresh",) * 6 + ("contention",) * 6
INTEL_REPEATS = 5
WINDOWS_BUILDS = ((SERVICES, "services", 960), (STREAM, "stream", 300),
                  (RUNTIME, "runtime", 720), (SUPERVISION, "supervision", 420))
WINDOWS_CASES = {
    SERVICES: (Case("services-serial", SERVICES, serial=True), Case("services-normal", SERVICES),
               Case("cmd", SERVICES, CMD),
               *(Case(f"powershell-{i:02d}-{mode}", SERVICES, POWERSHELL_TEST[2], contention=mode == "contention")
                 for i, mode in enumerate(WINDOWS_REPEATS, 1))),
    STREAM: (Case("cursor-fragments", STREAM),),
    RUNTIME: tuple(Case(f"runtime-{i}", RUNTIME, name) for i, name in enumerate(NATIVE_RUNTIME, 1)),
    SUPERVISION: tuple(Case(f"supervision-{i}", SUPERVISION, name) for i, name in enumerate(OWNED_TREE, 1)),
}
INTEL_CASES = (
    *(Case("prefix-" + suite.target, suite, serial=True) for suite in PREFIX),
    Case("multi-serial", MULTI, serial=True), Case("multi-normal", MULTI),
    *(Case(f"multi-isolated-{i:02d}", MULTI, ISOLATION_TEST[2]) for i in range(1, INTEL_REPEATS + 1)),
    Case("multi-inherited-origin", MULTI, ISOLATION_TEST[2], inherited_git=True),
)


def need(ok):
    if not ok:
        raise PrivacyError("Diagnostic contract failed")


def git(*args):
    return subprocess.run(["git", "--no-replace-objects", *args], cwd=ROOT, capture_output=True,
                          env=child_environment(os.environ), check=True, timeout=30).stdout


def clean_source(head):
    need(git("rev-parse", "HEAD").strip() == head.encode("ascii")
         and not git("status", "--porcelain=v1", "--untracked-files=normal"))


def verify_event(lane, head, env, event):
    run = env.get("GITHUB_RUN_ID", "")
    need(OID.fullmatch(head) and head != PRODUCT and re.fullmatch(r"[1-9][0-9]{0,14}", run)
         and env.get("GITHUB_REPOSITORY_ID") == REPOSITORY_ID and env.get("GITHUB_EVENT_NAME") == "push"
         and env.get("GITHUB_REF") == REF and env.get("GITHUB_SHA") == head and env.get("GITHUB_JOB") == lane
         and env.get("GITHUB_RUN_ATTEMPT") == "1"
         and env.get("GITHUB_WORKFLOW_REF") == f"OmegaMc1331/agentic-software-factory/{WORKFLOW}@{REF}"
         and event.get("created") is True and event.get("forced") is False and event.get("deleted") is False
         and event.get("after") == head and event.get("ref") == REF and event.get("before") == "0" * 40
         and event.get("repository", {}).get("id") == int(REPOSITORY_ID))
    return {"productSource": PRODUCT, "diagnosticSource": head, "runId": int(run), "attempt": 1,
            "target": TARGETS[lane], "lane": lane}


def checkout(lane):
    env = os.environ
    head = git("rev-parse", "HEAD").decode("ascii").strip()
    project = verify_event(lane, head, env, parse(bounded_read(Path(env["GITHUB_EVENT_PATH"]), JSON_LIMIT)))
    clean_source(head)
    need(git("rev-list", "--parents", "-n", "1", head).split() == [head.encode(), PRODUCT.encode()]
         and git("diff", "--name-status", "--no-renames", "-z", PRODUCT, head) ==
         b"".join(b"A\0" + name.encode() + b"\0" for name in ADDED))
    frozen = {name: sha256(git("show", f"{PRODUCT}:{name}")).hexdigest() for name in FROZEN}
    for name, expected in frozen.items():
        need(sha256(git("show", f"{head}:{name}")).hexdigest() == expected)
    return {**project, "frozenInputs": frozen}


def build_recipe(suites, release):
    package = suites[0].package
    need(all(suite.package == package for suite in suites))
    return ["cargo", "test", "--locked", "-j", "1", "-p", package,
            *(["--release", "--features", "embedded-dashboard"] if release else []),
            *[arg for suite in suites for arg in (["--lib"] if suite.kind == "lib" else ["--test", suite.target])],
            "--no-run", "--message-format=json"]


def release_environment(lane, source_epoch):
    # Resolve the existing release contract inside private capture. The pinned
    # compiler can include local paths in errors while querying its identity.
    keys = ("SOURCE_DATE_EPOCH", "CARGO_ENCODED_RUSTFLAGS", "CARGO_PROFILE_RELEASE_LTO")
    script = (
        "import json, os, sys\n"
        "from run import release_environment\n"
        "env = release_environment(os.environ, sys.argv[1])\n"
        "print(json.dumps({key: env[key] for key in sys.argv[2:]}))\n"
    )
    raw = lane.folder / "release-environment.log"
    captured = capture([sys.executable, "-B", "-c", script, source_epoch, *keys], raw,
                       cwd=ROOT / "scripts/v2_p14", environment=lane.env, timeout=70, limit=65_536,
                       progress=lambda elapsed: lane.emit("heartbeat", step="release-inputs", seconds=round(elapsed, 3)))
    need(captured.exit == 0 and captured.problem is None)
    resolved = parse(bounded_read(raw, 65_536))
    need(set(resolved) == set(keys) and all(isinstance(value, str) for value in resolved.values()))
    return {**lane.env, **resolved}


def release_inputs(environment, source_epoch):
    need(re.fullmatch(r"[1-9][0-9]{8,11}", source_epoch) and "RUSTFLAGS" not in environment
         and environment.get("SOURCE_DATE_EPOCH") == source_epoch
         and environment.get("CARGO_PROFILE_RELEASE_LTO") == "true"
         and environment.get("ASF_P14_PUBLIC_CI") == "1")
    flags = environment.get("CARGO_ENCODED_RUSTFLAGS", "")
    remaps = flags.split("\x1f")
    need(f"--remap-path-prefix={ROOT}=/asf/source" in remaps
         and any(flag.endswith("=/asf/toolchain") for flag in remaps)
         and any(flag.endswith("=/asf/cargo") for flag in remaps)
         and all(flag.startswith("--remap-path-prefix=") for flag in remaps))
    return {"profile": "release", "lto": True, "features": ["embedded-dashboard"],
            "sourceEpoch": int(source_epoch), "rustflagsSha256": sha256(flags.encode()).hexdigest()}


def verify_intel_recipe(argv, environment, epoch):
    need(argv == build_recipe((*PREFIX, MULTI), True))
    return release_inputs(environment, epoch)


def source_tests(suite, embedded):
    if suite.kind == "lib":
        sources = {path: bounded_read(path, JSON_LIMIT).decode("utf-8")
                   for path in suite.source.parent.rglob("*.rs")}
        found = unit_tests(suite.source, sources)
    else:
        found = declared_tests(bounded_read(suite.source, JSON_LIMIT).decode("utf-8"))
    if embedded and suite == Suite("factory-api", "api"):
        found.remove("serves_the_dashboard_index_from_dist")
    need(found)
    return frozenset(found)


def test_inventory(suite, selector, embedded):
    known = source_tests(suite, embedded)
    need(selector is None or selector in known)
    expected = frozenset((selector,)) if selector else known
    return expected, IGNORED_SERVICES & expected if suite == SERVICES else frozenset()


def check_marker(line, scope, observed, checkpoints):
    if b"ASF_QA_DETAIL:" in line:
        match = DETAIL.fullmatch(line.strip())
        need(match is not None)
        key, raw = (part.decode("ascii") for part in match.groups())
        value = approved_observation(scope, key, raw)
        need(value is not None and key not in observed)
        observed[key] = value
    elif b"ASF_QA_CHECKPOINT:" in line:
        marker = line[line.index(b"ASF_QA_CHECKPOINT:"):]
        match = CHECKPOINT.fullmatch(marker)
        need(match is not None)
        key = match[1].decode("ascii")
        need(key in CHECKPOINTS.get(scope, ()) and key not in checkpoints)
        checkpoints.append(key)


def libtest_result(raw, suite, expected, code):
    """Match an actual libtest result and its output blocks to one pinned executable."""
    lines = ANSI.sub(b"", raw).splitlines()
    starts = [row for line in lines if (row := SUITE_START.fullmatch(line))]
    results = [row for line in lines if (row := RESULT.fullmatch(line))]
    need(len(starts) == len(results) == 1 and int(starts[0][1]) == len(expected))
    result = results[0]
    counts = dict(zip(("passed", "failed", "ignored"), map(int, result.groups()[1:4]), strict=True))
    need(sum(counts.values()) == len(expected) and code == (101 if counts["failed"] else 0)
         and (result[1] == b"FAILED") == bool(counts["failed"]))
    rows, observations, checkpoints = {}, {}, {}
    active = None
    for line in lines:
        if match := ROWS.fullmatch(line):
            name, state = (part.decode("ascii") for part in match.groups())
            need(name in expected and name not in rows)
            rows[name] = state
            active = None
        elif match := TEST_OUTPUT.fullmatch(line):
            active = match[1].decode("ascii")
            need(active in rows and active not in observations)
            observations[active], checkpoints[active] = {}, []
        elif line in (b"successes:", b"failures:") or line.startswith(b"test result:"):
            active = None
        elif b"ASF_QA_DETAIL:" in line or b"ASF_QA_CHECKPOINT:" in line:
            need(active is not None)
            check_marker(line, (suite.package, suite.target, active), observations[active], checkpoints[active])
    need(set(rows) == expected and tuple(counts.values()) ==
         tuple(list(rows.values()).count(state) for state in ("ok", "FAILED", "ignored")))
    return {"counts": counts, "libtestSeconds": float(result[5]),
            "cases": {name: {"state": state, "observations": observations.get(name, {}),
                             "checkpoints": checkpoints.get(name, []),
                             "classification": "ASSERTION_FAILURE" if checkpoints.get(name) else
                             ("UNKNOWN" if state == "FAILED" else "COMPLETE")} for name, state in rows.items()}}


def assertions_pass(suite, report, expected, ignored):
    cases = report["cases"]
    if set(cases) != expected or any(row["state"] != ("ignored" if name in ignored else "ok")
                                     or row["checkpoints"] for name, row in cases.items()):
        return False
    if suite == SERVICES and POWERSHELL_TEST[2] in cases:
        fields = cases[POWERSHELL_TEST[2]]["observations"]
        flags = {"ide.ps." + name: 1 for name in POWERSHELL_SUCCESS | {"parent_sentinel"}}
        metrics = {"ide.ps." + name for name in ("startup_ms", "command_ms", "cleanup_ms", "cursor_queries", "cursor_responses")}
        return (set(fields) == set(flags) | metrics and all(fields[key] == value for key, value in flags.items())
                and fields["ide.ps.cursor_queries"] == fields["ide.ps.cursor_responses"])
    if suite == MULTI:
        fields = cases[ISOLATION_TEST[2]]["observations"]
        fixed = {"isolation." + key: value for key, value in {
            **dict.fromkeys(ISOLATION_SUCCESS, 1), **ISOLATION_STATUSES, "runs": 2,
        }.items()}
        denials = {"isolation." + name for name in ISOLATION_DENIALS}
        return (set(fields) == set(fixed) | denials and all(fields[key] == value for key, value in fixed.items())
                and all(not 200 <= fields[key] < 300 for key in denials))
    return True


@dataclass(frozen=True)
class Executable:
    path: Path
    digest: str


def executable_digest(path, deps, target):
    need(path.parent == deps)
    for folder in (deps.parent.parent, deps.parent, deps):
        directory(folder)
    before = path.lstat()
    need(not is_link(before) and stat.S_ISREG(before.st_mode) and before.st_nlink == 1
         and 64 <= before.st_size <= MEMBER_LIMIT and os.access(path, os.X_OK))
    checksum = sha256()
    count = 0
    with path.open("rb") as handle:
        prefix = handle.read(min(4096, before.st_size))
        verify_machine(prefix, target)
        checksum.update(prefix)
        count += len(prefix)
        while count < before.st_size:
            block = handle.read(min(1024 * 1024, before.st_size - count))
            need(bool(block))
            count += len(block)
            checksum.update(block)
        after = os.fstat(handle.fileno())
        need(not handle.read(1))
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_nlink")
    final = path.lstat()
    need(not is_link(after) and not is_link(final) and stat.S_ISREG(after.st_mode) and stat.S_ISREG(final.st_mode)
         and all(getattr(before, key) == getattr(after, key) == getattr(final, key) for key in fields))
    return checksum.hexdigest()


def project_build(raw, suites, deps, target, embedded):
    artifacts, builds, executables = {"new": 0, "reused": 0}, [], {}
    for line in raw.splitlines():
        if not line.startswith(b"{"):
            continue
        value = parse(line)
        if value.get("reason") == "build-finished":
            builds.append(value.get("success"))
        if value.get("reason") != "compiler-artifact":
            continue
        need(type(value.get("fresh")) is bool)
        artifacts["reused" if value["fresh"] else "new"] += 1
        cfg = value["target"]
        for suite in suites:
            if (cfg["name"] != suite.target or cfg["kind"] != [suite.kind]
                    or value.get("profile", {}).get("test") is not True):
                continue
            path = Path(value["executable"])
            suffix = r"\.exe" if target == TARGETS["windows"] else ""
            need(suite not in executables and Path(cfg["src_path"]).resolve() == suite.source.resolve()
                 and re.fullmatch(re.escape(suite.target) + r"-[a-f0-9]{16}" + suffix, path.name)
                 and (not embedded or ("embedded-dashboard" in value["features"])))
            executables[suite] = Executable(path, executable_digest(path, deps, target))
    need(builds == [True] and set(executables) == set(suites) and 0 < sum(artifacts.values()) <= 4096)
    return artifacts, executables


@contextmanager
def cpu_load(enabled):
    if not enabled:
        yield ()
        return
    children = []
    try:
        workers = max(1, min(2, (os.cpu_count() or 1) // 2))
        for _ in range(workers):
            children.append(subprocess.Popen(
                [sys.executable, "-c", "import time; stop=time.monotonic()+50\nwhile time.monotonic()<stop: pass"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW, env=child_environment(os.environ),
            ))
        yield tuple(children)
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=5)


class Lane:
    def __init__(self, folder, provenance):
        self.folder = folder
        self.source = provenance
        self.target = provenance["target"]
        self.lane = provenance["lane"]
        self.deadline = time.monotonic() + DEADLINES[self.lane]
        self.target_dir = ROOT / "target"
        self.env = {**os.environ, "CARGO_TARGET_DIR": str(self.target_dir), "CARGO_INCREMENTAL": "0",
                    "ASF_P14_PUBLIC_CI": "1", "NO_COLOR": "1", "PYTHONUTF8": "1", "CARGO_TERM_COLOR": "never"}
        for inherited in ("RUST_TEST_THREADS", "RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS", PS_SENTINEL):
            self.env.pop(inherited, None)

    def emit(self, kind, **record):
        print(json.dumps({"schemaVersion": 1, "kind": kind, **self.source, **record}, sort_keys=True), flush=True)

    def row(self, step, state, classification, *, code=None, seconds=None, evidence=None):
        receipt = {"step": step, "state": state, "classification": classification, "exit": code,
                   "seconds": seconds, "evidence": evidence or {}}
        self.emit("receipt", **receipt)
        return receipt

    def run(self, step, argv, seconds, project, *, cwd=ROOT, environment=None):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            return self.row(step, "BLOCKED", "TIME_BUDGET")
        path = self.folder / (step + ".log")
        operation = capture(argv, path, cwd=cwd, environment=self.env if environment is None else environment,
                            timeout=min(remaining, seconds), progress=lambda elapsed:
                            self.emit("heartbeat", step=step, seconds=round(elapsed, 3)))
        state, why, data = "FAIL", "INCOMPLETE_EVIDENCE", {}
        if operation.problem:
            why = operation.problem if operation.problem in ERRORS else "UNKNOWN"
        else:
            try:
                state, why, data = project(bounded_read(path, MAX_LOG), operation.exit)
            except (OSError, ValueError, TypeError, AttributeError, KeyError, subprocess.SubprocessError):
                pass
        return self.row(step, state, why, code=operation.exit, seconds=operation.seconds, evidence=data)

    def setup(self, step, argv, seconds):
        return self.run(step, argv, seconds, lambda _, code:
                        ("FAIL", "SETUP_FAILURE", {}) if code else ("PASS", "PASS", {"completed": True}))

    def build(self, step, suites, seconds, *, release=False, environment=None, epoch=None):
        deps = self.target_dir / ("release" if release else "debug") / "deps"
        argv = build_recipe(suites, release)
        execs = {}
        profile = verify_intel_recipe(argv, environment, epoch) if self.lane == "intel" else {"profile": "debug"}
        need(release == (self.lane == "intel"))
        clean_source(self.source["diagnosticSource"])

        def evidence(raw, code):
            if code:
                return "FAIL", "COMPILATION_FAILURE", {}
            cargo, verified = project_build(raw, suites, deps, self.target, release)
            execs.update(verified)
            return "PASS", "PASS", {**profile, "cargo": cargo, "executables": {
                suite.identity: {"sha256": exe.digest, "testSourceSha256":
                                 sha256(bounded_read(suite.source, JSON_LIMIT)).hexdigest()}
                for suite, exe in execs.items()}}

        result = self.run(step, argv, seconds, evidence, environment=environment)
        return result, execs if result["state"] == "PASS" else {}

    def case(self, step, suite, exe, *, selector=None, serial=False, contention=False, inherited_git=False):
        if exe is None:
            return self.row(step, "BLOCKED", "EXECUTABLE_UNAVAILABLE")
        try:
            clean_source(self.source["diagnosticSource"])
            need(executable_digest(exe.path, exe.path.parent, self.target) == exe.digest)
        except (OSError, ValueError, subprocess.SubprocessError):
            return self.row(step, "BLOCKED", "INVALID_EXECUTABLE_PROVENANCE")
        expected, ignored = test_inventory(suite, selector, self.lane == "intel")
        argv = [str(exe.path), "--show-output", *([selector, "--exact"] if selector else []),
                *(["--test-threads=1"] if serial else [])]
        env = dict(self.env)
        if suite == SERVICES:
            env[PS_SENTINEL] = "synthetic-r11-fixture-only"
        if inherited_git:
            config = self.folder / "synthetic-origin.gitconfig"
            with config.open("x", encoding="ascii") as fixture:
                fixture.write('[remote "origin"]\n url = https://github.com/fixture-unrelated/repository.git\n')
            env.pop("GIT_CONFIG", None)
            env.update(GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_COUNT="0")

        def evidence(raw, code):
            if code not in (0, 101):
                return "FAIL", "PROCESS_FAILURE", {}
            report = libtest_result(raw, suite, expected, code)
            report.update(suite=suite.identity, binarySha256=exe.digest,
                          threading="serial" if serial else "normal", contentionWorkers=len(children),
                          syntheticInheritedGit=inherited_git)
            if code:
                return "FAIL", "TEST_FAILURE", report
            if not assertions_pass(suite, report, expected, ignored) or any(child.poll() is not None for child in children):
                return "FAIL", "INCOMPLETE_ASSERTIONS", report
            return "PASS", "PASS", report

        try:
            with cpu_load(contention) as children:
                return self.run(step, argv, 40 if selector else 360, evidence,
                                cwd=ROOT / "crates" / suite.package, environment=env)
        except (OSError, subprocess.SubprocessError):
            return self.row(step, "FAIL", "CONTENTION_OR_CLEANUP_FAILURE")


def windows(lane):
    rows = []
    for suite, label, ceiling in WINDOWS_BUILDS:
        record, executables = lane.build(label + "-build", (suite,), ceiling)
        rows.append(record)
        rows.extend(case.execute(lane, executables.get(suite)) for case in WINDOWS_CASES[suite])
    return rows


def intel(lane):
    rows = []
    for step, ceiling in (("install-npm", 240), ("npm-ci", 300), ("frontend-build", 180)):
        receipt = lane.setup(step, [sys.executable, "-B", "scripts/v2_p14/ci.py", step], ceiling)
        rows.append(receipt)
        if receipt["state"] != "PASS":
            return rows
    epoch = git("show", "-s", "--format=%ct", PRODUCT).decode().strip()
    environment = release_environment(lane, epoch)
    inputs = release_inputs(environment, epoch)

    def warmup(raw, code):
        if code:
            return "FAIL", "COMPILATION_FAILURE", {}
        cargo, _ = project_build(raw, (), lane.target_dir / "release/deps", lane.target, True)
        return "PASS", "PASS", {**inputs, "cargo": cargo}

    rows.append(lane.run("production-warmup", [*MODES["build"][0], "--message-format=json"], 1500,
                         warmup, environment=environment))
    compiled, exes = lane.build("embedded-build", (*PREFIX, MULTI), 9000,
                                release=True, environment=environment, epoch=epoch)
    rows.append(compiled)
    rows.extend(case.execute(lane, exes.get(case.suite)) for case in INTEL_CASES)
    return rows


def required_steps(lane):
    if lane == "windows":
        return ("native-host", *(step for suite, label, _ in WINDOWS_BUILDS
                                 for step in (label + "-build", *(case.step for case in WINDOWS_CASES[suite]))))
    return ("native-host", "install-npm", "npm-ci", "frontend-build", "production-warmup", "embedded-build",
            *(case.step for case in INTEL_CASES))


def verify_case_receipt(case, body, digest, embedded):
    expected, ignored = test_inventory(case.suite, case.selector, embedded)
    need(set(body) == {"cases", "counts", "libtestSeconds", "suite", "binarySha256", "threading",
                       "contentionWorkers", "syntheticInheritedGit"}
         and body["suite"] == case.suite.identity and body["binarySha256"] == digest
         and body["threading"] == ("serial" if case.serial else "normal")
         and type(body["contentionWorkers"]) is int
         and body["contentionWorkers"] in ((1, 2) if case.contention else (0,))
         and body["syntheticInheritedGit"] is case.inherited_git
         and type(body["libtestSeconds"]) in (float, int) and 0 <= body["libtestSeconds"] <= 360
         and body["counts"] == {"passed": len(expected) - len(ignored), "failed": 0, "ignored": len(ignored)}
         and assertions_pass(case.suite, body, expected, ignored))
    for name, row in body["cases"].items():
        need(set(row) == {"state", "observations", "checkpoints", "classification"}
             and row["classification"] == "COMPLETE")
        for key, value in row["observations"].items():
            need(type(value) in (int, str) and approved_observation(
                (case.suite.package, case.suite.target, name), key, str(value)) == value)


def verify_build_receipt(body, suites, profile):
    need(set(body) == set(profile) | {"cargo", "executables"}
         and all(body[key] == value for key, value in profile.items())
         and set(body["executables"]) == {suite.identity for suite in suites})
    cargo = body["cargo"]
    need(set(cargo) == {"new", "reused"} and all(type(n) is int and n >= 0 for n in cargo.values())
         and 0 < sum(cargo.values()) <= 4096)
    result = {}
    for suite in suites:
        row = body["executables"][suite.identity]
        need(set(row) == {"sha256", "testSourceSha256"} and SHA256.fullmatch(row["sha256"])
             and row["testSourceSha256"] == sha256(bounded_read(suite.source, JSON_LIMIT)).hexdigest())
        result[suite] = row["sha256"]
    return result


def aggregate(lane, rows):
    steps = required_steps(lane)
    valid = (len(rows) == len(steps) and all(
        type(row) is dict and row.keys() == {"step", "state", "classification", "exit", "seconds", "evidence"}
        and row["step"] == step and row["state"] == row["classification"] == "PASS" and type(row["exit"]) is int
        and row["exit"] == 0 and type(row["seconds"]) in (int, float) and 0 <= row["seconds"] <= 9001
        and isinstance(row["evidence"], dict) and bool(row["evidence"])
        for row, step in zip(rows, steps, strict=True)))
    if not valid:
        return False
    observed = {row["step"]: row["evidence"] for row in rows}
    try:
        need(observed["native-host"] == {"completed": True})
        if lane == "windows":
            for suite, label, _ in WINDOWS_BUILDS:
                binaries = verify_build_receipt(observed[label + "-build"], (suite,), {"profile": "debug"})
                for case in WINDOWS_CASES[suite]:
                    verify_case_receipt(case, observed[case.step], binaries[suite], False)
        else:
            need(all(observed[step] == {"completed": True} for step in ("install-npm", "npm-ci", "frontend-build")))
            warm = observed["production-warmup"]
            profile = {key: warm[key] for key in ("profile", "features", "lto", "sourceEpoch", "rustflagsSha256")}
            need(profile["profile"] == "release" and profile["features"] == ["embedded-dashboard"]
                 and profile["lto"] is True and type(profile["sourceEpoch"]) is int
                 and SHA256.fullmatch(profile["rustflagsSha256"]) and set(warm) == set(profile) | {"cargo"})
            verify_build_receipt({**warm, "executables": {}}, (), profile)
            binaries = verify_build_receipt(observed["embedded-build"], (*PREFIX, MULTI), profile)
            for case in INTEL_CASES:
                verify_case_receipt(case, observed[case.step], binaries[case.suite], True)
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return False
    return True


def main():
    lane_id, = sys.argv[1:]
    need(lane_id in TARGETS)
    info = checkout(lane_id)
    with TemporaryDirectory(prefix="asf-d11-private-", dir=os.environ["RUNNER_TEMP"]) as folder:
        lane = Lane(Path(folder), info)
        host = lane.setup("native-host", [sys.executable, "-B", "scripts/v2_p14/package.py", "host",
                                         "--target", info["target"]], 120)
        rows = [host]
        if host["state"] == "PASS":
            rows.extend(windows(lane) if lane_id == "windows" else intel(lane))
        clean_source(info["diagnosticSource"])
        ok = aggregate(lane_id, rows)
        lane.emit("aggregate", result="PASS" if ok else "FAIL", required=len(required_steps(lane_id)),
                  receipts=len(rows), passed=sum(row["state"] == "PASS" for row in rows))
        return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, AttributeError, TypeError, KeyError, subprocess.SubprocessError):
        print('{"schemaVersion":1,"kind":"error","result":"FAIL","classification":"PROVENANCE_OR_CONTRACT_FAILURE"}')
        sys.exit(1)
