"""Validate D12's private libtest observations before any public projection."""

import re

from ci_privacy import PrivacyError, parse
from ci_rust import ANSI, CHECKPOINT, CHECKPOINTS, DETAIL, POWERSHELL_SUCCESS, POWERSHELL_TEST, approved_observation


CASES = (
    "environment", "input-startup-crlf", "input-prompt-crlf", "input-prompt-cr", "input-prompt-split-cr",
    "input-prompt-basic", "credential-filter", "credential-positive", "file-write", "file-read",
    "file-missing", "file-unexpected", "transport",
)
MARKER_TESTS = frozenset(("command_echo_cannot_satisfy_markers", "marker_capture_is_bounded",
                          "marker_split_and_multiple_observations", "marker_survives_fragmented_sgr_but_not_cursor_motion_or_wrapping"))
PROBE = "r12_native_probe"
TEST_ROW = re.compile(rb"test ([a-zA-Z_][a-zA-Z_0-9:]*) \.\.\. (ok|FAILED|ignored)(?:, .*)?")
TOTALS = re.compile(rb"test result: (ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored; \d+ measured; \d+ filtered out; finished in (\d+(?:\.\d+)?)s")
VERSION = re.compile(r"[0-9]{1,5}(?:\.[0-9]{1,5}){1,3}")
BOOLEAN = frozenset(("parent_sentinel", "root_authorized", "profile_approved", "child_running", "subscribed", "ready",
                     "prompt", "ready_at_submission", "prompt_at_submission", "raw_result", "sgr_result",
                     "second_snapshot_result", "final_marker", "auxiliary_marker", "stopped", "reaped"))
TIMERS = {"startup_ms": 25_000, "command_ms": 15_000, "cleanup_ms": 15_000}
COUNTERS = {"input_writes": 2, "snapshot_bytes": 128 * 1024, "live_chunks": 128 * 1024,
            "cursor_queries": 4097, "cursor_responses": 4096}
PROBE_FAILURES = {None, "fixture", "executable", "profile", "startup", "child_exited", "subscribe", "root_denied",
                  "output_limit", "cursor_write", "stream_closed", "startup_timeout", "prompt_timeout",
                  "input_write", "result_timeout", "cleanup"}
JOURNAL_PREFIX = {"input_consumed", "marker_prepared", "marker_emitted", "marker_error"}
WRITE = {"write_completed": "SUCCESS", "write_access_failure": "ACCESS_FAILURE", "write_io_failure": "IO_FAILURE"}
READ = {"read_completed": "SUCCESS", "read_missing": "MISSING", "read_unexpected": "UNEXPECTED_CONTENT",
        "read_access_failure": "ACCESS_FAILURE", "read_io_failure": "IO_FAILURE"}
SENTINEL = {"sentinel_absent": "ABSENT", "sentinel_present": "PRESENT"}


def need(condition):
    if not condition:
        raise PrivacyError("D12 observation contract failed")


def test_result(raw, names, code):
    lines = ANSI.sub(b"", raw).splitlines()
    rows = [(m[1].decode("ascii"), m[2].decode("ascii")) for line in lines if (m := TEST_ROW.fullmatch(line))]
    totals = [m for line in lines if (m := TOTALS.fullmatch(line))]
    need(len(totals) == 1 and len(rows) == len(names) and set(dict(rows)) == set(names))
    total = totals[0]
    actual = [sum(state == key for _, state in rows) for key in ("ok", "FAILED", "ignored")]
    need(actual == list(map(int, total.groups()[1:4])) and code == (101 if actual[1] else 0)
         and (total[1] == b"FAILED") == bool(actual[1]) and 0 <= float(total[5]) <= 100)
    return {"counts": dict(zip(("passed", "failed", "ignored"), actual, strict=True)),
            "seconds": float(total[5]), "tests": dict(rows)}, lines


def original_powershell(lines):
    test = POWERSHELL_TEST[2].encode("ascii")
    header = re.compile(rb"---- " + test + rb" (?:stdout|stderr) ----")
    observations, checkpoints, in_case = {}, [], False
    for line in lines:
        if line.startswith(b"---- "):
            in_case = header.fullmatch(line) is not None
        elif line in (b"successes:", b"failures:") or line.startswith(b"test result:"):
            in_case = False
        if b"ASF_QA_DETAIL:ide.ps." in line:
            match = DETAIL.fullmatch(line)
            need(in_case and match is not None)
            field, value = (part.decode("ascii") for part in match.groups())
            admitted = approved_observation(POWERSHELL_TEST, field, value)
            need(admitted is not None and field not in observations)
            observations[field] = admitted
        if b"ASF_QA_CHECKPOINT:ide.ps." in line:
            match = CHECKPOINT.fullmatch(line[line.index(b"ASF_QA_CHECKPOINT:"):])
            need(in_case and match is not None)
            field = match[1].decode("ascii")
            need(field in CHECKPOINTS[POWERSHELL_TEST] and field not in checkpoints)
            checkpoints.append(field)
    return {"observations": observations, "checkpoints": checkpoints}


def acceptance(proof, tests, baseline, ignored):
    fields = proof["observations"]
    need(fields.get("ide.ps.parent_sentinel") == 1)
    original = tests["tests"][POWERSHELL_TEST[2]]
    present = lambda keys: all(fields.get("ide.ps." + key) == 1 for key in keys)
    if (original == "ok" and tests["counts"]["failed"] == 0 and not proof["checkpoints"]
            and frozenset(name for name, state in tests["tests"].items() if state == "ignored") == ignored
            and present(POWERSHELL_SUCCESS) and fields["ide.ps.cursor_queries"] == fields["ide.ps.cursor_responses"]):
        return "PASS", "NOT_REPRODUCED" if baseline else "ORIGINAL_PASSED"
    did_reproduce = (original == "FAILED" and proof["checkpoints"] == ["ide.ps.completion"] and
                     fields.get("ide.ps.failure") == "marker_timeout" and
                     present(("ready", "command_sent", "stopped", "cleanup", "cursor_queries", "cursor_responses")))
    if baseline and did_reproduce:
        return "CONTROL", "REPRODUCED_MARKER_TIMEOUT"
    return "FAIL", "MARKER_TIMEOUT" if did_reproduce else "ORIGINAL_ASSERTION_FAILURE"


def identity(value):
    if value is None:
        return None
    need(set(value) == {"version", "desktop", "bitness", "consoleHost", "inputRedirected", "outputRedirected",
                        "loadedReadLine", "availableReadLine", "inputMode", "outputMode"})
    need(VERSION.fullmatch(value["version"]) and type(value["bitness"]) is int and value["bitness"] in (32, 64))
    for key in ("desktop", "consoleHost", "inputRedirected", "outputRedirected"):
        need(type(value[key]) is bool)
    for key in ("loadedReadLine", "availableReadLine"):
        need(value[key] is None or VERSION.fullmatch(value[key]))
    for key in ("inputMode", "outputMode"):
        need(value[key] is None or (type(value[key]) is int and 0 <= value[key] <= 0xFFFF))
    return value


def probe_journal(row, case):
    events = row["journal"]
    need(row["journal_state"] in {"observed", "missing", "invalid", "not_run"} and type(events) is list)
    need(bool(events) == (row["journal_state"] == "observed") and len(events) == len(set(events)))
    purpose = ({"identity_checked", "mode_unavailable"} if case == "environment" else
               {"expression_executed"} if case.startswith("input-") else
               {"credential_started", *SENTINEL} if case.startswith("credential-") else
               {"write_started", *WRITE} if case == "file-write" else
               {"read_seeded", "read_seed_failure", "read_started", *READ} if case.startswith("file-") else
               {"transport_executed"})
    observed = set(events)
    need(observed <= JOURNAL_PREFIX | purpose and (not events or events[0] == "input_consumed"))
    need(not events or row["input_writes"] == (2 if case == "input-prompt-split-cr" else 1))
    need("marker_emitted" not in observed or "marker_prepared" in observed)
    for start, allowed in (("credential_started", SENTINEL), ("write_started", WRITE), ("read_started", READ)):
        results = observed & allowed.keys()
        need(len(results) <= 1 and (not results or start in observed))
        if results:
            need(events.index(start) < events.index(next(iter(results))))
    need(not {"marker_emitted", "marker_error"} <= observed)
    return observed


def projected_probe(lines, case):
    prefix = b"ASF_R12_PROBE:"
    candidates = [line for line in lines if prefix in line]
    need(case in CASES and len(candidates) == 1 and candidates[0].startswith(prefix) and len(candidates[0]) <= 4096)
    row = parse(candidates[0][len(prefix):])
    need(set(row) == BOOLEAN | COUNTERS.keys() | TIMERS.keys() | {"failure", "identity", "journal", "journal_state", "proof"})
    need(all(type(row[key]) is bool for key in BOOLEAN) and row["parent_sentinel"] and row["failure"] in PROBE_FAILURES)
    need(all(type(row[key]) is int and 0 <= row[key] <= cap for key, cap in COUNTERS.items()))
    need(all(row[key] is None or (type(row[key]) is int and 0 <= row[key] <= cap) for key, cap in TIMERS.items()))
    need(row["proof"] in {"not_run", "missing", "exact", "unexpected", "unreadable"})
    need(row["cursor_responses"] <= row["cursor_queries"] and (not row["raw_result"] or row["sgr_result"]))
    if row["input_writes"]:
        need(all(row[key] for key in ("root_authorized", "profile_approved", "child_running", "subscribed", "ready", "ready_at_submission")))
        need(case == "input-startup-crlf" or (row["prompt"] and row["prompt_at_submission"]))
    if row["reaped"]:
        need(row["cleanup_ms"] is not None)
    host = identity(row["identity"])
    journal = probe_journal(row, case)
    def outcome(mapper):
        values = [status for event, status in mapper.items() if event in journal]
        return values[0] if values else "UNKNOWN" if row["input_writes"] else "NOT_RUN"
    sentinel, write, read = outcome(SENTINEL), outcome(WRITE), outcome(READ)
    marker = ("RAW" if row["raw_result"] else "SGR" if row["sgr_result"] else "SNAPSHOT_ONLY" if row["second_snapshot_result"]
              else "EMITTED_NOT_OBSERVED" if "marker_emitted" in journal else "PREPARED_NOT_CONFIRMED" if "marker_prepared" in journal
              else "UNKNOWN" if row["input_writes"] else "NOT_RUN")
    if row["final_marker"]:
        need("marker_emitted" in journal)
    if row["sgr_result"] or row["second_snapshot_result"]:
        need("marker_prepared" in journal)
    flags = {"inputConsumption": "OBSERVED" if "input_consumed" in journal else "UNKNOWN" if row["input_writes"] else "NOT_RUN",
             "expressionExecuted": "OBSERVED" if "expression_executed" in journal else "UNKNOWN" if case.startswith("input-") and row["input_writes"] else "NOT_RUN",
             "credentialOutcome": sentinel if case.startswith("credential-") else "NOT_RUN",
             "credentialCheck": ("EXECUTED" if sentinel in {"ABSENT", "PRESENT"} else "RESULT_NOT_RECEIVED" if row["input_writes"] else "NOT_RUN")
                                if case.startswith("credential-") else "NOT_RUN",
             "writeOutcome": write if case == "file-write" else "NOT_RUN", "readOutcome": read if case.startswith("file-") and case != "file-write" else "NOT_RUN",
             "markerTransport": marker}
    desired = ("identity_checked" in journal if case == "environment" else
               "expression_executed" in journal if case.startswith("input-") else
               sentinel == ("PRESENT" if case == "credential-positive" else "ABSENT") if case.startswith("credential-") else
               write == "SUCCESS" and row["proof"] == "exact" if case == "file-write" else
               read == "SUCCESS" and row["proof"] == "exact" if case == "file-read" else
               read == "MISSING" and row["proof"] == "missing" if case == "file-missing" else
               read == "UNEXPECTED_CONTENT" and row["proof"] == "unexpected" if case == "file-unexpected" else
               "transport_executed" in journal and row["auxiliary_marker"])
    healthy = row["stopped"] and row["reaped"] and row["journal_state"] != "invalid" and row["failure"] in (
        None, "result_timeout", "prompt_timeout", "startup_timeout", "stream_closed")
    if not healthy or (case == "credential-filter" and sentinel == "PRESENT"):
        return "FAIL", "SENTINEL_PRESENT" if case == "credential-filter" and sentinel == "PRESENT" else "PROBE_OR_CLEANUP_FAILURE", {**row, **flags}
    full = (desired and marker in {"RAW", "SGR"} and row["final_marker"] and row["failure"] is None and
            host is not None and host["desktop"] and host["bitness"] == 64 and host["consoleHost"] and
            not host["inputRedirected"] and not host["outputRedirected"] and row["cursor_queries"] == row["cursor_responses"])
    if case == "input-prompt-basic" and host and host["loadedReadLine"] is not None:
        return "FAIL", "READLINE_CONTROL_NOT_APPLIED", {**row, **flags}
    if not full:
        return "UNRESOLVED", "PROBE_RESULT_INCOMPLETE", {**row, **flags}
    control = case in {"credential-positive", "file-missing", "file-unexpected"}
    return "CONTROL" if control else "PASS", "EXPECTED_CONTROL" if control else "PROBE_OBSERVED", {**row, **flags}
