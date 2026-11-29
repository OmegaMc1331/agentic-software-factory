"""Project only bounded, checkout-owned diagnostic evidence."""

import re

from ci_privacy import PrivacyError, SHA256
from ci_python import COMPLETED, contract_details
from ci_results import ANSI, KEYBOARD_CASE, browser_details, count, count_duration
from ci_rust import CHECKPOINTS, DETAIL, SETTINGS_TEST, SHUTDOWN_TEST, approved_observation


STAGING_PREFIX = "test_ci_diagnostic_binary.DiagnosticBinaryTests."
LAUNCHER = "scripts/v2_p13/browser-diagnostics.test.mjs"
SETTINGS_ASSERTIONS = ("memory.settings.p05_root", "memory.settings.source_denied")
SHUTDOWN_ASSERTIONS = ("memory.shutdown.child_ready", "memory.shutdown.session_terminal",
                       "memory.shutdown.record_count", "memory.shutdown.record_state", "memory.shutdown.record_interrupted")
SOURCE_OBSERVATIONS = {"memory.source.status": 200, "memory.source.code": "ok", "memory.source.revision": 1,
                       "memory.source.fixture_git": 1, "memory.source.fixture_head": 1}
LIFECYCLE_OBSERVATIONS = {
    **SOURCE_OBSERVATIONS,
    **{"memory.ready." + field: 1 for field in (
        "admitted", "sources_resolved", "planner_registered", "spawn_observed", "spawn_completed", "running_session",
        "supervised", "input", "eof_ack", "cancel_requested", "cancel_resolved", "cleanup_confirmed",
    )},
    "memory.ready.early_response": 0,
    "memory.extract.status": 503,
    "memory.extract.code": "memory_storage_or_execution_unavailable",
}
CHILD_FAILURE = {b"ASF_QA_CHECKPOINT:memory.fixture.tempdir", b"ASF_QA_CHECKPOINT:memory.fixture.process"}
REGISTRATION = "UX real project registration and restoration entry"
NOTIFICATION = "NOTIF actual failed Planner, durable event, scoped deep link and read state"
BROWSER_CASES = {
    "full": ("UX first-run empty workspace and global Settings", REGISTRATION, "CMD keyboard palette focus, reference and real context",
             "UX CodeMirror save, preferences and real Source Control", NOTIFICATION, "UX cross-project switch, all presets and current views",
             "SET backend persistence, safe reload and no replayed mission", "SET acknowledged default layout applies to a new session and preserves existing sessions",
             "A11Y themes, five desktop sizes and truthful current UI", "A11Y actual major workspace surfaces", KEYBOARD_CASE),
    "keyboard": (REGISTRATION, NOTIFICATION, KEYBOARD_CASE),
}


def need(ok):
    if not ok:
        raise PrivacyError("Invalid diagnostic evidence")


def python_contracts(raw, inventory):
    raw = ANSI.sub(b"", raw)
    result, problem = contract_details(raw, inventory, 0)
    cases = list(COMPLETED.finditer(raw))
    staging = {case for case in inventory if case.startswith(STAGING_PREFIX)}
    need(problem is None and result["tests"] == len(cases) == len(inventory)
         and not result["ignored"] and len(staging) == 16)
    passed = [case[1].decode("ascii") for case in cases if case[0].rstrip(b"\r").endswith(b" ... ok")]
    need(len(passed) == len(inventory) and set(passed) == inventory)
    return {"suite": "p14-python-contracts", "tests": count(len(passed)), "passed": count(len(passed)),
            "stagingSuite": "linux-diagnostic-staging", "stagingPassed": len(staging)}


def launcher_contracts(raw):
    need(re.findall(rb"(?m)^ok ([0-9]+) [^\r\n]{1,320}\r?$", raw) == [b"1", b"2", b"3", b"4"])
    for label, expected in ((b"tests", b"4"), (b"pass", b"4"), (b"fail", b"0"),
                            (b"cancelled", b"0"), (b"skipped", b"0"), (b"todo", b"0")):
        need(re.findall(rb"(?m)^# " + label + rb" ([0-9]+)\r?$", raw) == [expected])
    return {"suite": "node-diagnostic-launcher", "tests": 4, "passed": 4}


def memory_markers(raw, scope, failed):
    need(scope in (SETTINGS_TEST, SHUTDOWN_TEST))
    name = scope[2].encode("ascii")
    raw = ANSI.sub(b"", raw)
    lines = raw.splitlines()
    outcome = b"FAILED" if failed else b"ok"
    counts = b"0 passed; 1 failed" if failed else b"1 passed; 0 failed"
    rows = re.findall(rb"(?m)^test ([a-z0-9_]+) \.\.\. (ok|FAILED|ignored)\r?$", raw)
    summaries = [line for line in lines if line.startswith(b"test result:")]
    header = b"---- " + name + b" stdout ----"
    headers = [line for line in lines if line.startswith(b"---- ") and line.endswith(b" stdout ----")]
    need(lines.count(b"running 1 test") == 1
         and rows == [(name, outcome)] and headers == [header] and len(summaries) == 1
         and re.fullmatch(rb"test result: " + outcome + rb"\. " + counts
                          + rb"; 0 ignored; 0 measured; 6 filtered out; finished in [0-9]{1,3}\.[0-9]{2}s", summaries[0]))
    start = lines.index(header)
    end_marker = b"failures:" if failed else b"successes:"
    end = lines.index(end_marker, start + 1) if end_marker in lines[start + 1:] else start
    need(lines.index(b"test " + name + b" ... " + outcome) < start < end < lines.index(summaries[0]))
    markers = [line.strip() for line in lines if line.strip().startswith((b"ASF_QA_DETAIL:", b"ASF_QA_CHECKPOINT:"))]
    block = {item.strip() for item in lines[start + 1:end]}
    need(all(line in block for line in markers))
    return markers


def observed_fields(markers, scope):
    observations = {}
    for line in markers:
        match = DETAIL.fullmatch(line)
        need(match is not None)
        key, value = (part.decode("ascii") for part in match.groups())
        observation = approved_observation(scope, key, value)
        need(observation is not None and key not in observations)
        observations[key] = observation
    return observations


def memory_case(raw, scope, exit_code, *, child_failure=False):
    need(type(exit_code) is int and exit_code == (101 if child_failure else 0))
    markers = memory_markers(raw, scope, child_failure)
    result = {"suite": "factory-api/memory", "testId": scope[2], "testExit": exit_code, "completedCases": 1}
    if child_failure:
        need(scope == SETTINGS_TEST and len(markers) == len(CHILD_FAILURE) and set(markers) == CHILD_FAILURE)
        return {**result, "scenario": "intentional-invalid-temp-directory", "outcome": "EXPECTED_CHILD_FAILURE",
                "childFailurePropagated": True}
    observations = observed_fields(markers, scope)
    expected = SOURCE_OBSERVATIONS if scope == SETTINGS_TEST else LIFECYCLE_OBSERVATIONS
    need(observations == expected)
    return {**result, "scenario": "synthetic-contaminated-parent", "outcome": "PASS", "observations": observations,
            "passedFrozenAssertions": list(SETTINGS_ASSERTIONS if scope == SETTINGS_TEST else SHUTDOWN_ASSERTIONS)}


def memory_failure(raw, scope, exit_code):
    result = {"suite": "factory-api/memory", "testId": scope[2], "testExit": exit_code}
    if exit_code != 101:
        return result
    markers = memory_markers(raw, scope, True)
    fields = [item for item in markers if item.startswith(b"ASF_QA_DETAIL:")]
    allowed = {marker.encode("ascii") for marker in CHECKPOINTS[scope]}
    checkpoints = sorted({item.removeprefix(b"ASF_QA_CHECKPOINT:") for item in markers} & allowed)
    return {**result, "observations": observed_fields(fields, scope),
            "checkpoints": [checkpoint.decode("ascii") for checkpoint in checkpoints]}


def browser_identity(record):
    expected = {"playwrightVersion": "1.64.1", "catalogBrowserVersion": "157.0", "firefoxRevision": "1555",
                "installedExecutableMatched": True}
    need(type(record) is dict and record == expected and record["installedExecutableMatched"] is True)
    return expected


def executable_proof(record, identity):
    expected = {"launchDescriptorVerified": True, "probeExit": 0, "binarySha256": identity["sha256"]}
    need(type(record) is dict and record == expected and record["launchDescriptorVerified"] is True
         and type(record["probeExit"]) is int and SHA256.fullmatch(expected["binarySha256"]))
    return expected


def journey(file, private, mode, identity, exit_code):
    projected = browser_details(file, exit_code, mode)
    if exit_code == 0:
        need(tuple(test["name"] for test in private["tests"]) == BROWSER_CASES[mode]
             and private["binarySha256"] == identity["sha256"] and private["cleanup"]["ownedServerExited"] is True
             and private["browserTargetLoss"] is None and not private["pageErrors"]
             and type(private["remoteWrites"]) is int and private["remoteWrites"] == 0
             and type(private["modelInvocations"]) is int and private["modelInvocations"] == 0)
        return {**projected, "browserLaunched": True, "ownedServerExited": True,
                "binarySha256": identity["sha256"], "lifecycle": "COMPLETED"}
    return projected


def timed(result):
    need(type(result.exit) is int and -(2 ** 31) <= result.exit < 2 ** 32)
    return {"exit": result.exit, "seconds": count_duration(result.seconds)}
