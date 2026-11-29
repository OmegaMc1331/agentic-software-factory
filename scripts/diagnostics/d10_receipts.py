"""Validate private libtest captures against the checkout's suites and checkpoints."""

import re

from ci_privacy import PrivacyError
from ci_rust import (
    ANSI, CHECKPOINT, CHECKPOINTS, CORE_POLICY_TEST, CORE_QUOTA_TEST, CORE_SCREENING_TEST,
    DETAIL, RESULT, SETTINGS_TEST, SHUTDOWN_TEST, SUITE_START, TEST_OUTPUT, approved_observation,
)

ROW = re.compile(rb"test ([a-z_][a-z_0-9:]*) \.\.\. (ok|FAILED|ignored)")
TERMINATORS = {b"successes:", b"failures:"}

SOURCE = {
    "memory.source.status": 200, "memory.source.code": "ok", "memory.source.revision": 1,
    "memory.source.fixture_git": 1, "memory.source.fixture_head": 1,
}
API_SUCCESS = {
    SETTINGS_TEST: SOURCE,
    SHUTDOWN_TEST: {
        **SOURCE, "memory.extract.status": 503, "memory.extract.code": "memory_storage_or_execution_unavailable",
        **{"memory.ready." + key: 1 for key in (
            "admitted", "sources_resolved", "planner_registered", "spawn_observed", "spawn_completed",
            "running_session", "supervised", "input", "eof_ack", "cancel_requested", "cancel_resolved",
            "cleanup_confirmed",
        )},
        "memory.ready.early_response": 0,
    },
}
API_ASSERTIONS = {
    SETTINGS_TEST: ["memory.settings.p05_root", "memory.settings.source_denied"],
    SHUTDOWN_TEST: ["memory.shutdown.child_ready", "memory.shutdown.session_terminal",
                    "memory.shutdown.record_count", "memory.shutdown.record_state", "memory.shutdown.record_interrupted"],
}
CORE_SUCCESS = {
    CORE_QUOTA_TEST: {
        **{"core.quota." + key: 1 for key in (
            "fixture_ready", "settings_review", "codex_configured", "source_resolved", "extractions", "planner_session",
            "process_started", "failed_record", "provider_limit_recorded", "session_linked", "already_recorded", "no_retry",
        )},
        "core.quota.extraction_outcome": "provider_quota",
    },
    CORE_POLICY_TEST: {
        f"core.{scope}.{key}": value for scope in ("role", "profile") for key, value in {
            "fixture_ready": 1, "settings_review": 1, "denied_source_resolved": 1, "denied_outcome": "policy_denied",
            "denied_sessions": 1, "denied_process": 0, "denied_failed_record": 1, "denied_candidates": 0, "denied_link": 1,
            "allowed_source_resolved": 1, "allowed_outcome": "ok", "successful_sessions": 1,
        }.items()
    },
    CORE_SCREENING_TEST: {"core.screening." + key: 1 for key in
                          ("settings_review", "content_rejected", "metadata_rejected", "no_invocation")},
}


def need(ok):
    if not ok:
        raise PrivacyError("Invalid diagnostic evidence")


def details(lines, scope):
    observed, checkpoints = {}, set()
    for line in lines:
        if line.startswith(b"ASF_QA_DETAIL:"):
            match = DETAIL.fullmatch(line)
            need(match is not None)
            key, raw = (part.decode("ascii") for part in match.groups())
            value = approved_observation(scope, key, raw)
            need(value is not None and key not in observed)
            observed[key] = value
        elif b"ASF_QA_CHECKPOINT:" in line:
            marker = line[line.index(b"ASF_QA_CHECKPOINT:"):]
            match = CHECKPOINT.match(marker)
            if match and (name := match[1].decode("ascii")) in CHECKPOINTS.get(scope, ()):
                checkpoints.add(name)
    return observed, sorted(checkpoints)


def libtest(raw, package, target, selectors, exit_code):
    """Require actual named results and an exact inventory for one libtest process."""
    lines = ANSI.sub(b"", raw).splitlines()
    starts = [match for line in lines if (match := SUITE_START.fullmatch(line))]
    totals = [match for line in lines if (match := RESULT.fullmatch(line))]
    need(len(starts) == len(totals) == 1 and int(starts[0][1]) == len(selectors))
    total = totals[0]
    counts = {key: int(total[i]) for i, key in enumerate(("passed", "failed", "ignored"), 2)}
    need(sum(counts.values()) == len(selectors) and (exit_code == 0) == (total[1] == b"ok")
         and (exit_code == 0 or exit_code == 101))
    rows, blocks = {}, {}
    active = None
    for line in lines:
        if found := ROW.fullmatch(line):
            name, state = (part.decode("ascii") for part in found.groups())
            need(name in selectors and name not in rows)
            rows[name] = state
            active = None
        elif found := TEST_OUTPUT.fullmatch(line):
            name = found[1].decode("ascii")
            need(name in selectors and name not in blocks)
            active = name
            blocks[name] = []
        elif line in TERMINATORS or line.startswith(b"test result:"):
            active = None
        elif active is not None:
            blocks[active].append(line.strip())
        elif line.strip().startswith((b"ASF_QA_DETAIL:", b"ASF_QA_CHECKPOINT:")):
            need(False)
    need(set(rows) == set(selectors)
         and list(counts.values()) == [list(rows.values()).count(state) for state in ("ok", "FAILED", "ignored")])
    cases = {}
    for name, state in rows.items():
        scope = package, target, name
        observed, checkpoints = details(blocks.get(name, ()), scope)
        cases[name] = {"state": state, "observations": observed, "checkpoints": checkpoints,
                       "diagnostic": checkpoints[0] if checkpoints else "UNKNOWN" if state == "FAILED" else "COMPLETE"}
    return {"counts": counts, "cases": cases}


def success_cases(report, expected):
    return all((case := report["cases"].get(scope[2], {})).get("state") == "ok"
               and case["observations"] == wanted and not case["checkpoints"]
               for scope, wanted in expected.items())


def negative_fixture(report, exit_code):
    case = report["cases"].get(SETTINGS_TEST[2], {})
    return exit_code == 101 and case.get("state") == "FAILED" and not case["observations"] and (
        set(case["checkpoints"]) == {"memory.fixture.tempdir", "memory.fixture.process"})
