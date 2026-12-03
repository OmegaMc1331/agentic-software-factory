"""Project Cargo and libtest diagnostics onto checkout-owned identifiers."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess

from ci_capture import child_environment
from ci_privacy import JSON_LIMIT, PrivacyError, bounded_read, parse, text_finding


NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_-]{0,127}")
MODULE = re.compile(r"(?:pub(?:\([^)]*\))? )?mod ([a-zA-Z_][a-zA-Z0-9_]*) \{")
MODULE_FILE = re.compile(r'(?m)^#\[path = "([A-Za-z0-9_/.-]+\.rs)"\]\nmod ([A-Za-z_][A-Za-z0-9_]*);$')
RAW_STRING = re.compile(r'(?s)\b(?:br|r)(#+)".*?"\1')
TEST_ATTR = re.compile(r"#\[(?:tokio::)?test(?:\([^]\r\n]*\))?\]")
FUNCTION = re.compile(r"(?:async )?fn ([a-zA-Z_][a-zA-Z0-9_]*)\(")
ANSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
RESULT = re.compile(
    rb"test result: (ok|FAILED)\. ([0-9]{1,7}) passed; ([0-9]{1,7}) failed; ([0-9]{1,7}) ignored;"
    rb" [0-9]{1,7} measured; [0-9]{1,7} filtered out; finished in ([0-9]{1,6}(?:\.[0-9]{1,3})?)s"
)
BUILD_DURATION = re.compile(rb"Finished .* target\(s\) in (?:(\d{1,4})m )?(\d{1,6}(?:\.\d{1,3})?)s")
SUITE_START = re.compile(rb"running ([0-9]{1,7}) tests?")
FAILURE = re.compile(rb"test (.{1,256}) \.\.\. FAILED")
MAX_FAILURES = 16
TEST_OUTPUT = re.compile(rb"---- (.{1,256}) stdout ----")
CHECKPOINT = re.compile(
    rb"(?:assertion .* failed: )?ASF_QA_CHECKPOINT:([a-z0-9._]{1,80})(?:$|: )"
)
DETAIL = re.compile(rb"ASF_QA_DETAIL:([a-z0-9._]{1,80})=([a-z0-9_]{1,48})")
SETTINGS_TEST = ("factory-api", "memory", "settings_are_revisioned_extraction_is_disabled_and_source_reads_use_p05")
SHUTDOWN_TEST = ("factory-api", "memory", "shutdown_cancels_an_owned_manual_memory_extractor_without_waiting_for_its_timeout")
SCREENING_TEST = ("factory-api", "memory", "source_screening_classifies_synthetic_matches_without_disclosing_inputs")
CORE_QUOTA_TEST = ("factory-core", "memory_context", "extractor_quota_is_classified_linked_and_never_automatically_retried")
CORE_POLICY_TEST = ("factory-core", "memory_context", "extractor_cannot_receive_file_evidence_outside_its_resolved_read_policy")
CORE_SCREENING_TEST = ("factory-core", "memory_context", "explicit_synthetic_credentials_keep_core_extraction_closed")
PTY_TEST = ("factory-runtime", "factory_runtime", "tests::slow_terminal_subscriber_does_not_stop_the_pty_or_healthy_stream")
POWERSHELL_TEST = ("factory-ide", "factory_ide", "native_acceptance::native_powershell_starts_with_filtered_os_environment")
ISOLATION_TEST = ("factory-api", "multi_project", "mcp_grants_delivery_and_deleted_projects_never_fall_back_to_another_project")
POWERSHELL_SUCCESS = frozenset((
    "fixture", "executable", "profile", "root", "created", "child", "subscribed", "snapshot",
    "ready", "command_sent", "command_completed", "proof", "content", "credential_filtered", "stopped", "cleanup",
))
ISOLATION_SUCCESS = frozenset((
    "fixture_started", "fixture", "distinct_projects", "client", "context_a", "context_b", "grant_a", "grant_b",
    "remote_a", "remote_b", "delivery_a_repo", "delivery_b_repo", "mcp_config_b", "mcp_list_b",
    "idle_before_close", "contexts_released", "close_b", "remove_b", "scoped_a", "default_a", "cleanup",
))
ISOLATION_STATUSES = {
    "delivery_a_status": 200, "delivery_b_status": 200, "mcp_register_status": 201,
    "mcp_list_status": 200, "deleted_status": 404,
}
ISOLATION_DENIALS = ("delivery_a_denied", "delivery_b_denied")
MEMORY_FIXTURE = frozenset("memory.fixture." + name for name in (
    "tempdir", "application", "git_spawn", "git_status", "register", "open", "auth", "process",
))
CORE_FIXTURE = frozenset("core.fixture." + name for name in (
    "process", "timeout", "tempdir", "capture", "service", "settings",
))
CHECKPOINTS = {
    POWERSHELL_TEST: {"ide.ps." + name for name in (
        "executable", "profile", "root", "start", "child", "subscribe", "ready", "command", "completion",
        "proof", "content", "stop", "cleanup",
    )},
    ISOLATION_TEST: {"isolation." + name for name in ISOLATION_SUCCESS | ISOLATION_STATUSES.keys()
                     | set(ISOLATION_DENIALS) | {"runs"}},
    SETTINGS_TEST:
        MEMORY_FIXTURE | {"memory.settings." + name for name in (
            "read", "default", "disabled", "update", "revision", "stale", "context",
            "p05_root", "source_resolution", "source_revision", "source_denied",
        )},
    SHUTDOWN_TEST:
        MEMORY_FIXTURE | {"memory.shutdown." + name for name in (
            "context", "fixture_script", "fixture_config", "settings", "child_ready", "extraction_join",
            "deadline", "server_join", "cancellation", "server", "interrupted_status", "session_count",
            "session_terminal", "process_cleanup", "record_count", "record_state", "record_interrupted",
        )},
    SCREENING_TEST: MEMORY_FIXTURE | {"memory.screening." + name for name in (
        "ordinary", "rejection", "category", "http_contract",
    )},
    CORE_QUOTA_TEST: CORE_FIXTURE | {"core.quota." + name for name in (
        "classification", "recorded", "persisted_classification", "link", "duplicate", "retry",
    )},
    CORE_POLICY_TEST: CORE_FIXTURE | {f"core.{group}.{name}" for group in ("role", "profile") for name in (
        "denial", "session", "process", "recorded", "link", "candidates", "allowed", "success",
    )},
    CORE_SCREENING_TEST: CORE_FIXTURE | {"core.screening.rejection", "core.screening.no_invocation"},
    ("factory-runtime", "lifecycle", "p11_resume_selects_current_memory_without_resurrecting_deleted_context"):
        CORE_FIXTURE,
    ("factory-projects", "projects", "concurrent_registration_and_open_share_one_runtime"):
        {"ownership.concurrent." + name for name in ("live_context", "close", "second_owner", "reopen")},
    ("factory-projects", "projects", "registry_mutations_cannot_relink_or_remove_a_runtime_owned_by_another_manager"):
        {"ownership.relink." + name for name in ("remove_locked", "relink_locked", "close", "after_close", "open_relinked")},
    PTY_TEST: {"pty." + name for name in (
        "fixture.executor", "child_start", "subscribe", "cursor", "ready", "start", "burst",
        "slow_overflow", "healthy_continuity", "byte_count", "resume", "alive",
        "disconnected", "persisted", "persisted_output",
    )},
}

MEMORY_RESPONSE = {
    "status": (100, 599),
    "code": frozenset((
        "invalid_memory_source", "sensitive_memory_content", "memory_policy_denied", "memory_limit",
        "memory_busy_or_limit", "stale_memory_revision", "memory_provider_unavailable",
        "memory_storage_or_execution_unavailable", "ok", "unknown",
    )),
    "phase": frozenset(("root", "reference", "parent", "open", "canonicalize", "containment", "snapshot", "revision", "content")),
    "screen_phase": frozenset(("source_screen",)),
    "screen_field": frozenset(("repository_content", "other_content", "metadata")),
    "category": frozenset((
        "invalid_file_reference", "unknown_workspace_root", "file_path_forbidden", "file_not_found",
        "file_revision_conflict", "file_limit", "file_resource_busy", "file_access_denied",
        "unsupported_file_content", "filesystem_error",
    )),
} | {"screen_" + name: (0, 1) for name in (
    "known_value", "environment", "agent_configuration", "token_prefix", "private_key", "credential_assignment",
)}
SOURCE_DETAIL = {f"memory.source.{field}": rule for field, rule in MEMORY_RESPONSE.items()} | {
    "memory.source.revision": (0, 1),
    "memory.source.fixture_git": (0, 1),
    "memory.source.fixture_head": (0, 1),
}
CORE_OUTCOMES = frozenset(("ok", "sensitive_source", "sensitive_content", "source_unavailable",
                           "policy_denied", "provider_quota", "agent_process", "cancelled", "unknown"))
CORE_SOURCE_SCREEN = {"screen_field": MEMORY_RESPONSE["screen_field"], "screen_environment": (0, 1)}
CORE_QUOTA_FIELDS = {
    **CORE_SOURCE_SCREEN, "extractions": (0, 64), "extraction_outcome": CORE_OUTCOMES,
    **dict.fromkeys(("fixture_ready", "settings_review", "codex_configured", "source_resolved",
                     "planner_session", "process_started", "failed_record", "provider_limit_recorded",
                     "session_linked", "already_recorded", "no_retry"), (0, 1)),
}
CORE_POLICY_FIELDS = {
    **CORE_SOURCE_SCREEN, **dict.fromkeys(("denied_outcome", "allowed_outcome"), CORE_OUTCOMES),
    **dict.fromkeys(("denied_sessions", "denied_candidates", "successful_sessions"), (0, 64)),
    **dict.fromkeys(("fixture_ready", "settings_review", "denied_source_resolved", "allowed_source_resolved",
                     "denied_process", "denied_failed_record", "denied_link"), (0, 1)),
}
OBSERVATIONS = {
    POWERSHELL_TEST: {"ide.ps." + key: rule for key, rule in {
        **dict.fromkeys(POWERSHELL_SUCCESS | {"parent_sentinel"}, (0, 1)),
        **dict.fromkeys(("startup_ms", "command_ms", "cleanup_ms"), (0, 60_000)),
        "cursor_queries": (0, 4096), "cursor_responses": (0, 4096),
        "failure": frozenset(("child_exited", "subscribe_failed", "cursor_write", "cursor_limit", "stream_closed",
                              "marker_timeout", "command_write", "missing_file", "invalid_file", "unknown")),
    }.items()},
    ISOLATION_TEST: {"isolation." + key: rule for key, rule in {
        **dict.fromkeys(ISOLATION_SUCCESS, (0, 1)),
        **dict.fromkeys((*ISOLATION_STATUSES, *ISOLATION_DENIALS), (100, 599)),
        "runs": (0, 2),
    }.items()},
    SETTINGS_TEST: SOURCE_DETAIL,
    SHUTDOWN_TEST: SOURCE_DETAIL | {f"memory.extract.{field}": rule for field, rule in MEMORY_RESPONSE.items()} | {
        "memory.ready." + name: (0, 1) for name in (
            "admitted", "sources_resolved", "planner_registered", "spawn_observed", "spawn_completed",
            "running_session", "supervised", "input", "eof_ack", "early_response",
            "cancel_requested", "cancel_resolved", "cleanup_confirmed",
        )
    },
    CORE_QUOTA_TEST: {f"core.quota.{key}": rule for key, rule in CORE_QUOTA_FIELDS.items()},
    CORE_POLICY_TEST: {f"core.{group}.{key}": rule for group in ("role", "profile")
                       for key, rule in CORE_POLICY_FIELDS.items()},
    CORE_SCREENING_TEST: {f"core.screening.{name}": (0, 1) for name in (
        "settings_review", "content_rejected", "metadata_rejected", "no_invocation",
    )},
    PTY_TEST: {"pty." + name: (0, 1) for name in (
        "cursor_answered", "start_sent", "resume_sent", "alive_seen", "healthy_overflow", "slow_overflow",
    )} | {"pty.bytes": (0, 16_777_216), "pty.burst_bytes": (0, 16_777_216)},
}


def approved_observation(scope, field, value):
    rule = OBSERVATIONS.get(scope, {}).get(field)
    if isinstance(rule, tuple) and len(value) <= 8 and value.isdecimal():
        number = int(value)
        return number if rule[0] <= number <= rule[1] else None
    if isinstance(rule, frozenset) and value in rule:
        return value
    return None


def portable_name(value):
    return isinstance(value, str) and NAME.fullmatch(value) and not text_finding(value)


def declared_tests(source, prefix=()):
    """Recognize conventionally formatted Rust test declarations."""
    modules = []
    found = set()
    attribute_indent = None
    source = RAW_STRING.sub(lambda match: "\n" * match[0].count("\n"), source)
    for line in source.splitlines():
        body = line.lstrip(" ")
        indent = len(line) - len(body)
        if not body or body.startswith(("//", "#[")):
            if TEST_ATTR.fullmatch(body):
                attribute_indent = indent
            continue
        if modules and indent == modules[-1][0] and body == "}":
            modules.pop()
        if module := MODULE.fullmatch(body):
            modules.append((indent, module[1]))
        if attribute_indent == indent and (function := FUNCTION.match(body)):
            parts = (*prefix, *(name for _, name in modules), function[1])
            name = "::".join(parts)
            if len(name) <= 256 and all(portable_name(part) for part in parts):
                found.add(name)
        attribute_indent = None
    return found


def absolute(root, path):
    return os.path.normcase(os.path.abspath(root / path))


@dataclass(frozen=True)
class Target:
    package: str
    name: str
    kind: str
    tests: frozenset

    def identifier(self):
        return {"package": self.package, "target": self.name, "kind": self.kind}


UNKNOWN_TARGET = Target("unknown", "unknown", "unknown", frozenset())


def target_key(package_id, target, root):
    kinds = target["kind"]
    if len(kinds) == 1 and kinds[0] in {"test", "bin", "lib"}:
        return package_id, kinds[0], target["name"], absolute(root, target["src_path"])
    return None


def unit_tests(source, sources):
    """Resolve the crate's conventional module files and explicit path attributes."""
    parent = source.parent
    prefixes = {source: ()}
    for file in sources:
        if file == source or not file.is_relative_to(parent):
            continue
        parts = file.relative_to(parent).with_suffix("").parts
        if parts not in {("lib",), ("main",)}:
            prefixes[file] = parts[:-1] if parts[-1] == "mod" else parts
    for file, prefix in list(prefixes.items()):
        for relative, name in MODULE_FILE.findall(sources[file]):
            member = (file.parent / relative).resolve()
            if member in prefixes and member != source:
                prefixes[member] = (*prefix, name)
    return {
        name for file, prefix in prefixes.items()
        for name in declared_tests(sources[file], prefix)
    }


def checkout_inventory(root, report):
    root = root.resolve()
    metadata = parse(report)
    members = set(metadata["workspace_members"])
    rows = subprocess.run(["git", "ls-files", "-z", "--cached", "--", "crates"], cwd=root,
                          env=child_environment(os.environ), check=True, capture_output=True, timeout=30).stdout
    if len(rows) > JSON_LIMIT:
        raise PrivacyError("Tracked source inventory exceeds its bound")
    sources = {}
    for raw in rows.split(b"\0"):
        path = Path(os.fsdecode(raw))
        if path.suffix != ".rs":
            continue
        file = root / path
        if path.is_absolute() or not file.resolve().is_relative_to(root) or file.is_symlink():
            raise PrivacyError("Unsafe tracked Rust source")
        sources[file.resolve()] = bounded_read(file, JSON_LIMIT).decode("utf-8")

    targets = {}
    for package in metadata["packages"]:
        name = package["name"]
        if package["id"] not in members or not portable_name(name):
            continue
        folder = Path(package["manifest_path"]).parent.resolve()
        if folder.parent != root / "crates":
            continue
        for target in package["targets"]:
            key = target_key(package["id"], target, root)
            source = Path(target["src_path"]).resolve()
            if not key or not portable_name(target["name"]) or source not in sources or not source.is_relative_to(folder):
                continue
            if key[1] in {"lib", "bin"} and source.parent == folder / "src":
                tests = unit_tests(source, sources)
            else:
                tests = declared_tests(sources[source])
            targets[key] = Target(name, target["name"], key[1], frozenset(tests))
    return targets


class CargoDiagnostics:
    def __init__(self, root, targets, command):
        self.root = root
        self.targets = targets
        self.testing = command[1] == "test" and "--no-run" not in command
        self.phase = {"fmt": "formatting", "clippy": "analysis"}.get(command[1], "build")
        self.build_complete = False
        self.build_seconds = None
        self.artifact_counts = {"newCargoArtifacts": 0, "reusedCargoArtifacts": 0}
        self.executables = {}
        self.suite = None
        self.launch_observed = False
        self.expected = None
        self.in_failure_output = False
        self.failed_symbols = []
        self.failure_output_test = None
        self.checkpoints = {}
        self.observations = {}
        self.pending_failure = None
        self.failures = []
        self.omitted = 0
        self.completed_suites = 0
        self.totals = {"passed": 0, "failed": 0, "ignored": 0}
        self.elapsed_tests = 0.0

    def build_message(self, line):
        try:
            event = json.loads(line)
            kind = event.get("reason")
            if kind == "build-finished" and type(event.get("success")) is bool:
                self.build_complete = event["success"]
                if self.build_complete and self.testing:
                    self.phase = "test-discovery"
            elif kind in {"compiler-artifact", "compiler-message"}:
                if kind == "compiler-artifact" and type(event.get("fresh")) is bool:
                    field = "reusedCargoArtifacts" if event["fresh"] else "newCargoArtifacts"
                    self.artifact_counts[field] += 1
                target = self.targets.get(target_key(event["package_id"], event["target"], self.root))
                if kind == "compiler-artifact" and target and event["profile"]["test"] is True and event.get("executable"):
                    self.executables[absolute(self.root, event["executable"])] = target
                elif kind == "compiler-message" and event["message"]["level"] == "error":
                    self.suite = target
                    if re.match(r"linking with .+ failed", event["message"].get("message", "")):
                        self.phase = "linking"
        except (ValueError, TypeError, KeyError, AttributeError):
            return

    def accept(self, raw, *, partial=False):
        if partial:
            raw = raw[:raw.rfind(b"\n") + 1]
        for line in raw.split(b"\n"):
            self.line(ANSI.sub(b"", line).strip())
        if not partial and self.pending_failure:
            self.complete_suite(self.pending_failure)
        return self

    def line(self, line):
        if not self.build_complete:
            if line.startswith(b"{"):
                self.build_message(line)
            return
        if self.build_seconds is None and self.phase in {"build", "test-discovery"}:
            if build := BUILD_DURATION.fullmatch(line):
                self.build_seconds = 60 * int(build[1] or b"0") + float(build[2])
        if not self.testing:
            return
        if self.expected is not None:
            self.test_line(line)
        elif line.startswith(b"Running ") and line.endswith(b")"):
            _, marker, executable = line[:-1].rpartition(b" (")
            name = absolute(self.root, executable.decode("utf-8", errors="replace")) if marker and b"\0" not in executable else None
            self.suite = self.executables.get(name)
            self.launch_observed = True
            self.phase = "test-discovery"
        elif line.startswith(b"Doc-tests "):
            self.suite = None
            self.launch_observed = True
            self.phase = "test-discovery"
        elif self.launch_observed and (started := SUITE_START.fullmatch(line)):
            self.expected = int(started[1])
            self.phase = "test-execution"

    def test_line(self, line):
        if line == b"failures:":
            self.in_failure_output = True
            self.failure_output_test = None
        if self.in_failure_output and self.suite:
            if output := TEST_OUTPUT.fullmatch(line):
                test = output[1].decode("ascii", errors="replace")
                self.failure_output_test = test if test != "unknown" and test in self.failed_symbols else None
            elif self.failure_output_test:
                key = (self.suite.package, self.suite.name, self.failure_output_test)
                if checkpoint := CHECKPOINT.match(line):
                    marker = checkpoint[1].decode("ascii")
                    if marker in CHECKPOINTS.get(key, ()):
                        self.checkpoints.setdefault(self.failure_output_test, marker)
                elif detail := DETAIL.fullmatch(line):
                    field, value = (part.decode("ascii") for part in detail.groups())
                    approved = approved_observation(key, field, value)
                    if approved is not None:
                        self.observations.setdefault(self.failure_output_test, {}).setdefault(field, approved)
        if result := RESULT.fullmatch(line):
            passed, failed, ignored = map(int, result.groups()[1:4])
            if passed + failed + ignored != self.expected or (result[1] == b"ok") == bool(failed):
                return
            if failed:
                # The modes use Cargo's default fail-fast behavior. Count the
                # last manifest-shaped summary of a failed suite only once,
                # after the protected log has closed.
                self.pending_failure = result
            elif not self.in_failure_output:
                self.complete_suite(result)
        elif not self.in_failure_output and (failed := FAILURE.fullmatch(line)) and len(self.failed_symbols) < MAX_FAILURES + 1:
            candidate = failed[1].decode("ascii", errors="replace")
            self.failed_symbols.append(candidate if self.suite and candidate in self.suite.tests else "unknown")

    def complete_suite(self, result):
        passed, failed, ignored = map(int, result.groups()[1:4])
        if sum(self.totals.values()) + passed + failed + ignored > 10_000_000:
            raise PrivacyError("Test counts exceed their bound")
        for key, count in zip(self.totals, (passed, failed, ignored)):
            self.totals[key] += count
        self.completed_suites += 1
        self.elapsed_tests += float(result[5])
        if failed:
            symbols = self.failed_symbols if len(self.failed_symbols) == failed else ["unknown"] * min(failed, MAX_FAILURES)
            count = min(len(symbols), MAX_FAILURES)
            suite = (self.suite or UNKNOWN_TARGET).identifier()
            for symbol in symbols[:count]:
                entry = {"suite": suite, "testId": symbol}
                if checkpoint := self.checkpoints.get(symbol):
                    entry.update(checkpoint=checkpoint, classification="ASSERTION_FAILURE")
                if observations := self.observations.get(symbol):
                    entry["observations"] = observations
                self.failures.append(entry)
            self.omitted = failed - count
        self.expected = None
        self.launch_observed = False
        self.failed_symbols = []
        self.failure_output_test = None
        self.checkpoints = {}
        self.observations = {}
        self.phase = "test-execution" if failed else "between-test-suites"

    def fields(self):
        output = {"phase": self.phase}
        if any(self.artifact_counts.values()):
            output.update(self.artifact_counts)
        if self.testing:
            output["completedTestCount"] = self.totals["passed"] + self.totals["failed"]
            output["ignoredTestCount"] = self.totals["ignored"]
        if self.suite:
            output["suite"] = self.suite.identifier()
        if self.failures:
            output["failedTests"] = self.failures
        if self.omitted:
            output["failuresOmitted"] = self.omitted
        if self.build_seconds is not None:
            output["cargoBuildSeconds"] = self.build_seconds
        if self.completed_suites:
            output["completedTestSeconds"] = round(self.elapsed_tests, 3)
        return output
