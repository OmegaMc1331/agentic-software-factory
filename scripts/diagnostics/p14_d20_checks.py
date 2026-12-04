"""Windows release measurements, Intel terminal observations, and independent audits."""

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
import time

from ci_resources import sample
from ci_rust import ANSI, CHECKPOINTS, RESULT, CargoDiagnostics, absolute, checkout_inventory
from dependencies import AUDIT
from p14_d20 import CANDIDATE, CONTENDED, FRESH, Rejected, SHA, digest, emit, require
from p14_d20_assets import OUTPUT, verify_assets
from run import MODES

PTY = "tests::slow_terminal_subscriber_does_not_stop_the_pty_or_healthy_stream"
PTY_DIAGNOSTIC_ONLY = {
    "tests::terminal_diagnostics_distinguish_byte_and_chunk_overflow",
    "tests::terminal_fragmented_stream_keeps_order_across_concurrent_batches",
}
PTY_BASELINE_REQUIRED = {
    PTY,
    "tests::terminal_receiver_wakes_for_data_then_drains_after_close",
    "tests::terminal_snapshot_and_live_output_do_not_overlap",
    "tests::terminal_close_drains_queued_output_before_disconnecting",
}
PTY_REQUIRED = PTY_BASELINE_REQUIRED | PTY_DIAGNOSTIC_ONLY
PTY_PREFIX = b"ASF_D20_PTY:"
PTY_DETAILS = re.compile(rb"(?m)^ASF_QA_DETAIL:pty\.([a-z_]+)=([0-9]{1,8})$")
PTY_FIELDS = {"bytes", "burst_bytes", "cursor_answered", "start_sent", "resume_sent", "alive_seen",
              "healthy_overflow", "slow_overflow"}
TALLY = re.compile(rb"(?m)^test result: (ok|FAILED)\. ([0-9]{1,5}) passed; ([0-9]{1,5}) failed; "
                   rb"([0-9]{1,5}) ignored; ([0-9]{1,5}) measured; ([0-9]{1,5}) filtered out;")
RUNTIME_LABEL = ("factory-runtime", "factory_runtime", PTY)
MIB = 1 << 20
MIN_DISK = 7 << 30


def windows_release_env(environment, source, sysroot, compiler_commit, epoch):
    require(SHA.fullmatch(compiler_commit) and re.fullmatch(r"[0-9]{9,12}", epoch))
    flags = [f"--remap-path-prefix={source}=/asf/source"]
    for path, virtual in ((Path(environment["CARGO_HOME"]).resolve(), "/asf/cargo"), (sysroot, "/asf/toolchain")):
        flags.extend(f"--remap-path-prefix={spelling}={virtual}" for spelling in dict.fromkeys((str(path), path.as_posix())))
    flags.extend((f"--remap-path-prefix={source.as_posix()}=/asf/source", "-C", "link-arg=/PDBALTPATH:%_PDB%",
                  f"--remap-path-prefix={sysroot / 'lib/rustlib/src/rust'}=/rustc/{compiler_commit}"))
    return environment | {"CARGO_PROFILE_RELEASE_LTO": "true", "CARGO_ENCODED_RUSTFLAGS": "\x1f".join(flags),
                          "SOURCE_DATE_EPOCH": epoch}


class ReleaseProgress:
    def __init__(self, lane, step, targets, command):
        self.lane, self.step = lane, step
        self.targets, self.command = targets, command
        self.started = time.monotonic()
        self.report_at = self.started
        self.minimum = {}
        self.low = 0
        self.samples = 0

    def __call__(self, output):
        current = sample(self.lane.source, self.lane.env)
        self.samples += 1
        for key, value in current.items():
            self.minimum[key] = min(self.minimum.get(key, value), value)
        self.low = self.low + 1 if current.get("commitHeadroomBytes", 0) < 768 * MIB else 0
        now = time.monotonic()
        if now >= self.report_at:
            progress = CargoDiagnostics(self.lane.source, self.targets, self.command).accept(bytes(output), partial=True)
            fields = progress.fields()
            emit({"kind": "progress", "schemaVersion": 1, "lane": "windows", "step": self.step,
                  "seconds": round(now - self.started, 3), "capturedBytes": len(output), "resources": current,
                  "phase": fields["phase"], "newCargoArtifacts": progress.artifact_counts["newCargoArtifacts"],
                  "reusedCargoArtifacts": progress.artifact_counts["reusedCargoArtifacts"]})
            self.report_at = now + 60
        return current.get("availableDiskBytes", 0) >= MIN_DISK and self.low < 3


def names_from_test_list(raw):
    names = []
    for line in raw.splitlines():
        if line.endswith(b": test"):
            name = line.removesuffix(b": test").decode("ascii")
            require(re.fullmatch(r"[a-zA-Z0-9_:]{1,180}", name), "TEST_DISCOVERY_REJECTED")
            names.append(name)
        else:
            require(not line or re.fullmatch(rb"[0-9]{1,5} tests?, [0-9]{1,5} benchmarks?", line),
                    "TEST_DISCOVERY_REJECTED")
    require(len(names) <= 5000 and len(set(names)) == len(names), "TEST_DISCOVERY_REJECTED")
    return names


def rust_metadata(lane, package, timeout, *, library_only=False, source=None, env=None):
    source = lane.source if source is None else source
    raw = lane.check(lane.cargo_command(["cargo", "metadata", "--locked", "--no-deps", "--format-version", "1"], env=env),
                     timeout=timeout, cwd=source, env=env)
    metadata = json.loads(raw)
    members = [item for item in metadata["packages"] if item["name"] == package and item["id"] in metadata["workspace_members"]]
    require(len(members) == 1, "TEST_INVENTORY_REJECTED")
    targets = checkout_inventory(source, raw)
    expected = {(target["name"], target["kind"][0]) for target in members[0]["targets"]
                if target.get("test") is True and target["kind"] in ((["lib"],) if library_only else (["lib"], ["test"]))}
    require(expected and len(expected) <= 24, "TEST_INVENTORY_REJECTED")
    return targets, expected


def cargo_artifacts(raw, lane, package, profile, expected, *, runtime=None):
    root = runtime.source if runtime else lane.source
    target_dir = runtime.target if runtime else Path(lane.env["CARGO_TARGET_DIR"]).resolve()
    target = target_dir / profile / "deps"
    artifacts = {}
    seen_finish = []
    for line in raw.splitlines():
        if not line.startswith(b'{"reason"'):
            continue
        event = json.loads(line)
        if event["reason"] == "build-finished":
            seen_finish.append(event["success"])
        if event["reason"] != "compiler-artifact" or event["profile"]["test"] is not True:
            continue
        info = event["target"]
        key = (info["name"], info["kind"][0])
        if key not in expected:
            continue
        source = Path(info["src_path"]).resolve(strict=True)
        require(source.is_relative_to(root / "crates" / package) and event.get("executable"),
                "TEST_EXECUTABLE_REJECTED")
        binary = Path(event["executable"])
        if runtime:
            require(source == root / "crates/factory-runtime/src/lib.rs" and
                    event.get("fresh") is False and binary.resolve(strict=True) == binary, "TEST_EXECUTABLE_REJECTED")
        else:
            binary = binary.resolve(strict=True)
        require(binary.parent == target and key not in artifacts and
                re.fullmatch(re.escape(key[0]) + r"-[a-f0-9]{16}(?:\.exe)?", binary.name), "TEST_EXECUTABLE_REJECTED")
        artifacts[key] = binary
    require(seen_finish == [True] and set(artifacts) == expected, "TEST_EXECUTABLE_REJECTED")
    return artifacts


def release_api_library(raw, root):
    source = (root / "crates/factory-api/src/lib.rs").resolve()
    events = []
    for line in raw.splitlines():
        if not line.startswith(b'{"reason"'):
            continue
        event = json.loads(line)
        if (event["reason"] == "compiler-artifact" and event["profile"]["test"] is False and
                event["target"]["name"] == "factory_api" and Path(event["target"]["src_path"]).resolve() == source):
            events.append(event)
    require(1 <= len(events) <= 8 and all("embedded-dashboard" in event["features"] for event in events),
            "EMBEDDED_FEATURE_REJECTED")
    return events


def executed_release_suites(raw, lane, compiled):
    by_path = {absolute(lane.source, path): key for key, path in compiled.items()}
    completed = {}
    doctests = None
    current = None
    for raw_line in raw.splitlines():
        line = ANSI.sub(b"", raw_line).strip()
        if line.startswith(b"Running ") and line.endswith(b")"):
            _, delimiter, pathname = line[:-1].rpartition(b" (")
            require(delimiter and absolute(lane.source, pathname.decode("utf-8")) in by_path, "TEST_EXECUTABLE_REJECTED")
            current = by_path[absolute(lane.source, pathname.decode("utf-8"))]
        elif line == b"Doc-tests factory_api":
            current = ("factory_api", "doc")
        elif match := RESULT.fullmatch(line):
            require(current is not None and current not in completed, "TEST_INVENTORY_REJECTED")
            counts = {key: int(count) for key, count in zip(("passed", "failed", "ignored"), match.groups()[1:4], strict=True)}
            counts["seconds"] = float(match[5])
            if current == ("factory_api", "doc"):
                require(doctests is None, "TEST_INVENTORY_REJECTED")
                doctests = counts
            else:
                completed[current] = counts
            current = None
    require(current is None and set(completed) == set(compiled) and doctests is not None, "TEST_INVENTORY_REJECTED")
    return completed, doctests


def windows_release(lane):
    base = ("source", "runner")
    lane.step("npm-version", lane.npm_bootstrap, depends=base)
    lane.step("npm-ci", lane.npm_install, depends=("npm-version",))
    prepared = {}

    def candidate_output(step, began):
        source = lane.rows["source"]["evidence"]
        require(lane.source == lane.worktree == lane.work / "source" and source["executedSource"] == CANDIDATE,
                "ASSET_OUTPUT_ASSOCIATION_REJECTED")
        lane.verify_checkout(lane.source, CANDIDATE, source["candidateTree"], lane.remaining(step, began))
        return lane.source / OUTPUT

    def frontend(began):
        output = candidate_output("frontend-build", began)
        require(not output.exists(follow_symlinks=False), "ASSET_OUTPUT_STALE")
        status, _ = lane.npm_command("frontend-build", began, ["run", "build"])
        if status.exit != 0 or status.problem:
            return status, None
        try:
            proof = verify_assets(lane.source, candidate_output("frontend-build", began), CANDIDATE)
        except Rejected as error:
            raise Rejected(error.code, error.evidence, result=status) from None
        prepared["assets"] = {key: proof[key] for key in ("referenceManifestSha256", "observedManifestSha256")}
        return status, proof

    lane.step("frontend-build", frontend, depends=("npm-ci",))

    def release_assets(step, began):
        output = candidate_output(step, began)
        proof = verify_assets(lane.source, output, CANDIDATE)
        require(all(proof[key] == expected for key, expected in prepared["assets"].items()),
                "ASSET_OUTPUT_ASSOCIATION_REJECTED")
        return prepared["assets"]

    def inputs(began):
        toolchain = lane.rows["toolchain"]["evidence"]
        sysroot = Path(lane.check([lane.rustc, "--print", "sysroot"], timeout=8).decode("utf-8").strip()).resolve(strict=True)
        require(sysroot / "bin" / "rustc.exe" == lane.rustc, "TOOLCHAIN_SELECTION_MISMATCH")
        epoch = lane.check([lane.git, "show", "-s", "--format=%ct", "HEAD"], timeout=8).decode("ascii").strip()
        lane.env = windows_release_env(lane.env, lane.source, sysroot, toolchain["rustcCommit"], epoch)
        prepared["targets"], prepared["expected"] = rust_metadata(lane, "factory-api", lane.remaining("release-inputs", began))
        require(Path(lane.env["CARGO_TARGET_DIR"]) == lane.source / "target" and
                not (lane.source / "target/release").exists(follow_symlinks=False), "RELEASE_TARGET_STALE")
        before = sample(lane.source, lane.env)
        require(before.get("commitHeadroomBytes", 0) >= 1400 * MIB and before.get("availableDiskBytes", 0) >= MIN_DISK,
                "RESOURCE_PREFLIGHT")
        return None, {"profile": "release", "lto": True, "sourceDateEpoch": int(epoch), "releaseTargetShared": True,
                      "embeddedTargetCount": len(prepared["expected"]), "resources": before}

    lane.step("release-inputs", inputs, depends=("toolchain", "frontend-build"))

    def build(step, mode, began):
        command = MODES[mode][0]
        argv = lane.cargo_command([*command[:2], "--message-format=json", *command[2:]])
        asset_binding = release_assets(step, began)
        progress = ReleaseProgress(lane, step, prepared["targets"], command)
        status, raw = lane.command(argv, timeout=lane.remaining(step, began), progress=progress)
        diagnostic = CargoDiagnostics(lane.source, prepared["targets"], command).accept(raw, partial=bool(status.problem))
        evidence = diagnostic.fields() | {"minResources": progress.minimum, "resourceSamples": progress.samples,
                                           "compilerBinding": lane.compiler_sha256, "frontendAssets": asset_binding,
                                           "sourceCommit": CANDIDATE}
        if status.exit == 0 and not status.problem:
            try:
                release_assets(step, began)
            except Rejected as error:
                raise Rejected(error.code, evidence | {"frontendAssetFailure": error.evidence}, result=status) from None
            evidence["frontendAssetsReverified"] = True
            require(diagnostic.build_complete and diagnostic.build_seconds is not None, "BUILD_EVIDENCE_INCOMPLETE")
            api_library = release_api_library(raw, lane.source)
            evidence["embeddedDashboard"] = True
            if mode == "build":
                binary = lane.source / "target/release/factory.exe"
                evidence["productionSha256"] = digest(binary, lane.target)
                prepared["productionApi"] = api_library
            else:
                compiled = cargo_artifacts(raw, lane, "factory-api", "release", prepared["expected"])
                completed, doctests = executed_release_suites(raw, lane, compiled)
                prepared.update(compiled=compiled, completed=completed)
                require(sum(item["passed"] for item in completed.values()) > 0 and
                        not any(item["failed"] for item in [*completed.values(), doctests]), "TEST_INVENTORY_REJECTED")
                evidence["doctests"] = doctests
                evidence["productionApiLibraryReused"] = any(
                    current["fresh"] is True and current["filenames"] == original["filenames"]
                    for current in api_library for original in prepared["productionApi"])
        return status, evidence

    lane.step("production-build", lambda began: build("production-build", "build", began), depends=("release-inputs",))
    lane.step("embedded-run", lambda began: build("embedded-run", "embedded-tests", began), depends=("production-build",))

    def inventory(began):
        rows = []
        for key, executable in sorted(prepared["compiled"].items()):
            sha = digest(executable, lane.target)
            raw = lane.check([executable, "--list", "--format", "terse"],
                             timeout=min(8, lane.remaining("embedded-inventory", began)))
            count = len(names_from_test_list(raw))
            summary = prepared["completed"][key]
            require(count == summary["passed"] + summary["failed"] + summary["ignored"], "TEST_INVENTORY_REJECTED")
            rows.append({"target": key[0], "kind": key[1], "sha256": sha, "listed": count, **summary})
        return None, {"suites": rows, "inventoryMatchesExecution": True}

    lane.step("embedded-inventory", inventory, depends=("embedded-run",))


def pty_observation(raw):
    lines = [line.removeprefix(PTY_PREFIX) for line in raw.splitlines() if line.startswith(PTY_PREFIX)]
    if not lines:
        return None
    require(len(lines) == 1 and len(lines[0]) <= 4096, "PTY_EVIDENCE_REJECTED")
    data = json.loads(lines[0])
    optional = {"persisted_success", "terminal_released", "fixture_removed"}
    require(set(data) == {"healthy", "slow", "burst_bytes", "resume", "alive", *optional}, "PTY_EVIDENCE_REJECTED")

    def number(value, cap):
        return type(value) is int and 0 <= value <= cap

    require(type(data["resume"]) is bool and type(data["alive"]) is bool and
            all(type(data[key]) is bool or data[key] is None for key in optional) and
            number(data["burst_bytes"], 4 << 20), "PTY_EVIDENCE_REJECTED")
    byte_limit, chunk_limit = 2 << 20, 256
    for queue in (data["healthy"], data["slow"]):
        bounds = {"initial": (byte_limit, chunk_limit), "peak": (byte_limit, chunk_limit),
                  "enqueued": (8 << 20, 4 << 20), "dequeued": (8 << 20, 4 << 20), "arrivals": (4 << 20,) * 4}
        times = ("first_dequeue_us", "last_dequeue_us")
        counters = ("notifies", "waits", "wakes", "max_wait_us", "close_code")
        require(set(queue) == {*bounds, *times, *counters, "overflow"}, "PTY_EVIDENCE_REJECTED")
        for field, cap in bounds.items():
            require(type(queue[field]) is list and len(queue[field]) == len(cap) and
                    all(number(value, top) for value, top in zip(queue[field], cap)), "PTY_EVIDENCE_REJECTED")
        require(all(queue[key] is None or number(queue[key], 120_000_000) for key in times) and
                all(number(queue[key], cap) for key, cap in zip(counters, (4 << 20, 4 << 20, 4 << 20, 120_000_000, 3))) and
                queue["wakes"] <= queue["waits"], "PTY_EVIDENCE_REJECTED")
        if overflow := queue["overflow"]:
            require(type(overflow) is list and len(overflow) == 5 and all(number(value, cap) for value, cap in zip(
                overflow, (3, byte_limit, chunk_limit, byte_limit + 1, 120_000_000))), "PTY_EVIDENCE_REJECTED")
            code, bytes_queued, chunks, incoming, _ = overflow
            require(code != 0 and code == (int(bytes_queued + incoming > byte_limit) | (int(chunks >= chunk_limit) << 1))
                    and queue["close_code"] == 1, "PTY_EVIDENCE_REJECTED")
        else:
            require(queue["overflow"] is None and queue["close_code"] != 1, "PTY_EVIDENCE_REJECTED")
    return data


@dataclass(frozen=True)
class RuntimeBuild:
    instrumented: bool
    source: Path
    commit: str
    tree: str
    target: Path

    def evidence(self):
        return {"sourceCommit": self.commit, "sourceTree": self.tree, "instrumented": self.instrumented}


def original_pty_details(plain):
    observed = [(key.decode("ascii"), int(value)) for key, value in PTY_DETAILS.findall(plain)]
    if not observed:
        return None
    result = dict(observed)
    require(len(observed) == len(result) and set(result) == PTY_FIELDS and
            0 <= result["burst_bytes"] <= result["bytes"] <= 8 << 20 and
            all(result[key] in (0, 1) for key in PTY_FIELDS - {"bytes", "burst_bytes"}), "PTY_EVIDENCE_REJECTED")
    return result


def intel_pty(lane):
    builds = {}
    inventories = {}

    def build(instrumented, step, began):
        source = lane.rows["source"]["evidence"]
        context = RuntimeBuild(
            instrumented, lane.source if instrumented else lane.worktree,
            source["diagnostic"] if instrumented else CANDIDATE,
            source["diagnosticTree" if instrumented else "candidateTree"],
            lane.work / ("target-instrumented" if instrumented else "target-baseline"),
        )
        require(lane.worktree == lane.work / "source" and lane.source != lane.worktree and
                source["runtimeSources"] == {"baseline": CANDIDATE, "instrumented": source["diagnostic"]} and
                source["diagnostic"] != CANDIDATE, "SOURCE_REJECTED")
        lane.verify_checkout(context.source, context.commit, context.tree, lane.remaining(step, began))
        require(not context.target.exists(follow_symlinks=False), "TEST_EXECUTABLE_REJECTED")
        context.target.mkdir()
        env = lane.env | {"CARGO_TARGET_DIR": str(context.target)}
        _, expected = rust_metadata(lane, "factory-runtime", min(30, lane.remaining(step, began)), library_only=True,
                                    source=context.source, env=env)
        require(expected == {("factory_runtime", "lib")}, "TEST_INVENTORY_REJECTED")
        argv = lane.cargo_command(["cargo", "test", "--message-format=json", "--locked", "-p", "factory-runtime",
                                   "--lib", "-j", "1", "--no-run"], env=env)
        status, raw = lane.command(argv, cwd=context.source, env=env, timeout=lane.remaining(step, began))
        evidence = context.evidence() | {"compilerBinding": lane.compiler_sha256, "host": lane.target}
        if status.exit or status.problem:
            return status, evidence
        try:
            artifacts = cargo_artifacts(raw, lane, "factory-runtime", "debug", expected, runtime=context)
            binary = artifacts[("factory_runtime", "lib")]
            identity = digest(binary, lane.target)
            require(all(binary != other and identity != other_sha for _, other, other_sha in builds.values()),
                    "TEST_EXECUTABLE_REJECTED")
            lane.verify_checkout(context.source, context.commit, context.tree, lane.remaining(step, began))
        except Rejected as error:
            raise Rejected(error.code, evidence | (error.evidence or {}), result=status) from None
        except OSError:
            raise Rejected("TEST_EXECUTABLE_REJECTED", evidence, result=status) from None
        builds[instrumented] = context, binary, identity
        return status, evidence | {"executableSha256": identity}

    def executable(instrumented):
        context, binary, identity = builds[instrumented]
        require(context.instrumented is instrumented and binary.parent == context.target / "debug/deps" and
                digest(binary, lane.target) == identity, "TEST_EXECUTABLE_REJECTED")
        return context, binary, context.evidence() | {"executableSha256": identity}

    def inventory(instrumented, step, began):
        context, binary, evidence = executable(instrumented)
        raw = lane.check([binary, "--list", "--format", "terse"], cwd=context.source, timeout=lane.remaining(step, began))
        names = names_from_test_list(raw)
        if instrumented:
            require(PTY_REQUIRED.issubset(names), "TEST_INVENTORY_REJECTED")
        else:
            require(PTY_BASELINE_REQUIRED.issubset(names) and not PTY_DIAGNOSTIC_ONLY.intersection(names),
                    "TEST_INVENTORY_REJECTED")
        counts = {"libraryTests": len(names), "contendedTests": sum("terminal" in name for name in names)}
        inventories[instrumented] = counts
        return None, evidence | counts | {"requiredSelectors": True}

    for instrumented, step in ((False, "runtime-baseline-build"), (True, "runtime-build")):
        lane.step(step, lambda began: build(instrumented, step, began), depends=("toolchain",))
        inventory_step = step.removesuffix("-build") + "-inventory"
        lane.step(inventory_step, lambda began: inventory(instrumented, inventory_step, began), depends=(step,))

    def run(instrumented, step, began, args, selector, mode, count_key):
        context, binary, evidence = executable(instrumented)
        expected = inventories[instrumented][count_key] if count_key else 1
        status, raw = lane.command([binary, *args, "--show-output"], cwd=context.source, timeout=lane.remaining(step, began))
        plain = ANSI.sub(b"", raw).replace(b"\r\n", b"\n")
        summaries = list(TALLY.finditer(plain))
        observation = pty_observation(plain) if instrumented else None
        details = original_pty_details(plain)
        require(instrumented or PTY_PREFIX not in plain, "TEST_EXECUTABLE_REJECTED")
        outcome = re.findall(rb"(?m)^test " + PTY.encode() + rb" \.\.\. (ok|FAILED|ignored)$", plain)
        code_set = CHECKPOINTS[RUNTIME_LABEL] | {"pty.fixture.released", "pty.fixture.removed"}
        checkpoint = next((name for name in sorted(code_set)
                           if b"ASF_QA_CHECKPOINT:" + name.encode() in plain), None)
        counts = dict(zip(("passed", "failed", "ignored"), (int(value) for value in summaries[0].groups()[1:4]),
                          strict=True)) if len(summaries) == 1 else None
        if counts:
            counts["executed"] = counts["passed"] + counts["failed"]
        evidence |= {"counts": counts, "expectedTests": expected, "selector": selector, "mode": mode,
                     "targetOutcome": outcome[0].decode("ascii") if len(outcome) == 1 else None,
                     "checkpoint": checkpoint, "originalDetails": details, "queue": observation}
        if status.exit == 0 and not status.problem:
            verified = (counts and counts["passed"] == expected and counts["failed"] == counts["ignored"] == 0 and
                        evidence["targetOutcome"] == "ok" and details and details["burst_bytes"] >= 280 * 8192 and
                        all(details[key] == 1 for key in ("start_sent", "resume_sent", "alive_seen", "slow_overflow")) and
                        details["healthy_overflow"] == 0)
            if instrumented:
                verified = (verified and observation and observation["resume"] and observation["alive"] and
                            all(observation[key] is True for key in ("persisted_success", "terminal_released", "fixture_removed")) and
                            observation["burst_bytes"] >= 280 * 8192 and observation["slow"]["overflow"] and
                            observation["healthy"]["overflow"] is None)
            if not verified:
                raise Rejected("PTY_EVIDENCE_REJECTED", evidence, result=status)
        return status, evidence

    matrix = [
        (False, "runtime-serial", ["--test-threads=1"], "library", "serial", "libraryTests"),
        (False, "runtime-normal", [], "library", "normal", "libraryTests"),
        (False, "pty-baseline-contended", ["terminal"], "terminal", "normal", "contendedTests"),
        *((True, name, ["--exact", PTY], PTY, "isolated", None) for name in FRESH),
        *((True, name, ["terminal"], "terminal", "normal", "contendedTests") for name in CONTENDED),
    ]
    for instrumented, step, args, selector, mode, count_key in matrix:
        lane.step(step, lambda began: run(instrumented, step, began, args, selector, mode, count_key),
                  depends=("runtime-inventory" if instrumented else "runtime-baseline-inventory",))


def dependency_audit(lane):
    lane.step("npm-version", lane.npm_bootstrap, depends=("source", "runner"))
    lane.step("npm-ci", lane.npm_install, depends=("npm-version",))

    def npm_audit(step, began, scope):
        result, raw = lane.npm_command(step, began, ["audit", "--package-lock-only", "--audit-level=high", "--json", *scope])
        if result.problem:
            return result, None
        data = json.loads(raw)["metadata"]["vulnerabilities"]
        levels = ("info", "low", "moderate", "high", "critical", "total")
        counts = {level: data[level] for level in levels}
        require(all(type(value) is int and 0 <= value <= 10000 for value in counts.values()) and
                sum(counts[level] for level in levels[:-1]) == counts["total"], "NPM_AUDIT_RESULT_REJECTED")
        return result, {"findings": counts, "scope": "production" if scope else "full"}

    lane.step("npm-full", lambda began: npm_audit("npm-full", began, []), depends=("npm-version",))
    lane.step("npm-production", lambda began: npm_audit("npm-production", began, ["--omit=dev"]), depends=("npm-version",))

    def rustsec(began):
        folder = lane.work / "rustsec"
        folder.mkdir()
        helper = "from pathlib import Path; import sys; from dependencies import auditor; auditor(Path(sys.argv[1]))"
        lane.check([sys.executable, "-B", "-c", helper, folder], cwd=lane.source / "scripts/v2_p14",
                   timeout=min(100, lane.remaining("rustsec", began)), code="RUSTSEC_SETUP_FAILED")
        binary = folder / "tools/cargo-audit"
        sha = digest(binary, lane.target)
        database = folder / "advisory-db"
        result, raw = lane.command([binary, "audit", "--json", "--db", database, "--file", lane.source / "Cargo.lock"],
                                   timeout=lane.remaining("rustsec", began))
        if result.problem:
            return result, None
        parsed = json.loads(raw)
        count = parsed["vulnerabilities"]["count"]
        warnings = sum(len(entries) for entries in parsed["warnings"].values())
        require(type(count) is int and 0 <= count <= 10000 and 0 <= warnings <= 10000, "RUSTSEC_RESULT_REJECTED")
        revision = lane.check([lane.git, "rev-parse", "HEAD"], cwd=database,
                              timeout=min(8, lane.remaining("rustsec", began))).decode("ascii").strip()
        require(SHA.fullmatch(revision), "RUSTSEC_RESULT_REJECTED")
        return result, {"vulnerabilities": count, "warnings": warnings, "databaseCommit": revision,
                        "toolArchiveSha256": AUDIT[("Linux", "x86_64")][1], "toolSha256": sha}

    # RustSec only needs Cargo.lock. It remains eligible even if npm
    # preparation, installation, or its audit failed.
    lane.step("rustsec", rustsec, depends=("source", "runner"))

    def inventory(began):
        output = lane.work / "dependency-inventory"
        lane.cargo_command(["cargo"])
        result, _ = lane.command([sys.executable, "-B", "scripts/v2_p14/dependencies.py",
                                  "--output", output, "--inventory-only"], timeout=lane.remaining("dependency-inventory", began))
        if result.exit or result.problem:
            return result, None
        bom = json.loads((output / "sbom.cdx.json").read_bytes())
        review = json.loads((output / "license-review.json").read_bytes())
        distinct = {entry["bom-ref"] for entry in bom["components"]}
        require((bom["bomFormat"], bom["specVersion"]) == ("CycloneDX", "1.6") and
                0 < len(distinct) == len(bom["components"]) == review["componentCount"] <= 10000,
                "SBOM_RESULT_REJECTED")
        missing = review["missingLicenseText"]
        evidence = {"components": len(distinct), "missingLicenseTexts": len(missing),
                    "sbomSha256": sha256((output / "sbom.cdx.json").read_bytes()).hexdigest(),
                    "noticesSha256": sha256((output / "THIRD-PARTY-NOTICES.txt").read_bytes()).hexdigest()}
        require(not missing, "LICENSE_TEXT_MISSING")
        return result, evidence

    lane.step("dependency-inventory", inventory, depends=("toolchain", "npm-ci"))
