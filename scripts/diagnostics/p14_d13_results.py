"""Strict, value-free projections for the bounded D13 Windows comparison."""

import re

from ci_privacy import parse, PrivacyError
from ci_rust import ANSI, CHECKPOINT, CHECKPOINTS, DETAIL, POWERSHELL_SUCCESS, POWERSHELL_TEST, approved_observation

ORIGINAL = POWERSHELL_TEST[2]
CMD = "native_development_terminal_io_resize_reconnect_and_cleanup"
CASES = {
    "startup": ("asf", "startup_independent"),
    "startup-positive": ("asf", "startup_synthetic_positive"),
    "asf-inline": ("asf", "r11_startup_inline"),
    "portable-inline": ("portable", "r11_startup_inline"),
    "native-inline": ("native", "r11_startup_inline"),
    "asf-credential": ("asf", "inline_credential"),
    "asf-d12-bootstrap": ("asf", "d12_bootstrap_inline"),
    "asf-function": ("asf", "simple_function"),
    "asf-root": ("asf", "inline_root"),
    "asf-write": ("asf", "inline_write"),
    "asf-read": ("asf", "inline_read"),
    "asf-journal": ("asf", "inline_journal"),
}
COMPARE = ("asf-inline", "portable-inline", "native-inline")
RECONSTRUCT = tuple(CASES)[6:]
TEST_SEPARATOR = b"ASF_R13_TERMINAL:"
VERSION = re.compile(r"[0-9]{1,5}(?:\.[0-9]{1,5}){1,3}")
STARTUP = {
    "version": VERSION, "edition": {"desktop", "core", "other"}, "bitness": {32, 64},
    "host": {"console", "other"}, "stdin": {0, 1}, "stdout": {0, 1}, "loaded": VERSION,
    "available": VERSION, "input_mode": range(65536), "output_mode": range(65536),
    "root": {"authorized", "denied"}, "journal_write": {"ok", "failed"},
    "journal_read": {"ok", "failed", "unexpected"},
}
LAUNCH_FAILURES = {"setup", "profile", "root_denied", "launch", "subscribe", "conpty", "ownership", "observation"}
SESSION_FLAGS = {"started", "startupObserved", "inputAttempted", "inputFlushed", "liveResult", "snapshotResult",
                 "stopped", "reaped", "outputClosed"}
SESSION_FAILURES = {None, "output_limit", "cursor_write", "startup_timeout", "input_write",
                    "result_timeout", "stream_closed", "output_read", "cleanup"}


def need(condition):
    if not condition:
        raise PrivacyError("D13 evidence is invalid")


def bounded(value, cap):
    return type(value) is int and 0 <= value <= cap


def libtest(raw, selector, exit_code, ignored=False):
    lines = ANSI.sub(b"", raw).splitlines()
    test = re.escape(selector.encode("ascii"))
    report = re.compile(rb"test " + test + rb" \.\.\. (ok|FAILED)(?:, .*)?")
    totals = re.compile(rb"test result: (ok|FAILED)\. ([01]) passed; ([01]) failed; 0 ignored; 0 measured; [0-9]+ filtered out; finished in [0-9.]+s")
    rows = [match[1] for line in lines if (match := report.fullmatch(line))]
    results = [match.groups() for line in lines if (match := totals.fullmatch(line))]
    expected = (b"ok", b"1", b"0") if exit_code == 0 else (b"FAILED", b"0", b"1")
    need(exit_code in {0, 101} and rows == [expected[0]] and results == [expected] and (not ignored or exit_code == 0))
    # Project test output only when it was emitted by the selected execution.
    prefix = b"---- " + selector.encode() + b" "
    body, headers, active = [], 0, False
    for line in lines:
        if line.startswith(b"---- "):
            active = line in (prefix + b"stdout ----", prefix + b"stderr ----")
            headers += int(active)
        elif line in {b"successes:", b"failures:"} or line.startswith(b"test result:"):
            active = False
        elif active:
            body.append(line)
    if ignored:
        need(headers == 1)
    return body


def original(raw, selector, code):
    body = libtest(raw, selector, code)
    if selector == CMD:
        return ("PASS" if code == 0 else "FAIL"), {"test": CMD}
    fields, checkpoints = {}, []
    for line in body:
        if b"ASF_QA_DETAIL:ide.ps." in line:
            match = DETAIL.fullmatch(line)
            need(match is not None)
            name, value = (part.decode("ascii") for part in match.groups())
            observed = approved_observation(POWERSHELL_TEST, name, value)
            need(observed is not None and name not in fields)
            fields[name] = observed
        if b"ASF_QA_CHECKPOINT:" in line:
            check = CHECKPOINT.fullmatch(line[line.index(b"ASF_QA_CHECKPOINT:"):])
            need(check is not None)
            name = check[1].decode("ascii")
            need(name in CHECKPOINTS[POWERSHELL_TEST] and name not in checkpoints)
            checkpoints.append(name)
    proof = {"test": ORIGINAL, "observations": fields, "checkpoints": checkpoints}
    return original_state(proof, code), proof


def original_state(proof, code):
    need(set(proof) == {"test", "observations", "checkpoints"} and proof["test"] == ORIGINAL and code in {0, 101})
    fields, checkpoints = proof["observations"], proof["checkpoints"]
    need(type(fields) is dict and fields.get("ide.ps.parent_sentinel") == 1 and type(checkpoints) is list and
         len(set(checkpoints)) == len(checkpoints) and set(checkpoints) <= CHECKPOINTS[POWERSHELL_TEST])
    for key, value in fields.items():
        admitted = approved_observation(POWERSHELL_TEST, key, str(value))
        need(admitted is not None and type(value) is type(admitted) and value == admitted)
    if code == 0:
        need(not checkpoints and all(fields.get("ide.ps." + key) == 1 for key in POWERSHELL_SUCCESS)
             and fields.get("ide.ps.cursor_queries") == fields.get("ide.ps.cursor_responses"))
    return "PASS" if code == 0 else "FAIL"


def identity_fields(fields):
    need(type(fields) is dict and fields.keys() <= STARTUP.keys())
    for key, value in fields.items():
        rule = STARTUP[key]
        if value == "unavailable" or key in {"loaded", "available"} and value == "none":
            continue
        if isinstance(rule, re.Pattern):
            need(type(value) is str and rule.fullmatch(value) is not None)
        else:
            need(type(value) is (int if key in {"bitness", "stdin", "stdout", "input_mode", "output_mode"} else str) and value in rule)


def verified_observation(row, name, env_count):
    need(type(row) is dict and row.get("case") == name and name in CASES)
    if set(row) == {"case", "failure"}:
        need(row["failure"] in LAUNCH_FAILURES)
        return "FAIL", row
    need(set(row) == {"case", "harness", "configuration", "session", "result", "startup", "startupIdentityRejected", "credential", "fileProof"})
    harness, recipe = CASES[name]
    need(row["harness"] == harness)
    config = row["configuration"]
    need(type(config) is dict and config.get("backend") in ({"system"} if harness == "native" else {"system", "sideloaded"}))
    need(config == {"recipe": recipe, "backend": config["backend"], "rootBounded": True, "parentSentinel": True,
                    "filteredKeyCount": env_count, "rows": 28, "cols": 100, "deadlineMs": 10_000,
                    "cursorPolicy": "dsr_home", "frame": "crlf"} and config["parentSentinel"] is True and config["rootBounded"] is True and
         all(type(config[key]) is int for key in ("filteredKeyCount", "rows", "cols", "deadlineMs")))
    session = row["session"]
    need(type(session) is dict and set(session) == SESSION_FLAGS | {"queries", "responses", "failure", "startupMs", "inputMs", "cleanupMs", "childExit"})
    need(all(type(session[key]) is bool for key in SESSION_FLAGS) and session["started"] and session["failure"] in SESSION_FAILURES)
    need(bounded(session["queries"], 65) and bounded(session["responses"], min(64, session["queries"])) and
         all(session[key] is None or bounded(session[key], 35_000) for key in ("startupMs", "inputMs")) and
         bounded(session["cleanupMs"], 20_000) and (session["childExit"] is None or bounded(session["childExit"], 0xFFFFFFFF)))
    need(session["childExit"] is None or session["reaped"] or session["failure"] == "cleanup")
    need(session["startupObserved"] == (session["startupMs"] is not None))
    need(not session["inputAttempted"] or session["startupObserved"])
    need(not session["inputFlushed"] or session["inputAttempted"])
    need(not session["liveResult"] or session["startupObserved"])
    is_startup = name.startswith("startup")
    if is_startup:
        need(not session["inputAttempted"] and not session["inputFlushed"] and session["inputMs"] is None)
    elif session["inputFlushed"]:
        need(session["inputMs"] is not None)
    observed = session["liveResult"] or session["snapshotResult"]
    evaluated = (observed and session["inputFlushed"])
    result = row["result"]
    expected = ({"STARTUP_OBSERVED", "UNKNOWN"} if name == "startup" else {"EVALUATED", "UNKNOWN"}
                if name in (*COMPARE, "asf-d12-bootstrap", "asf-function") else {"OP_OK", "ROOT_DENIED", "UNKNOWN"}
                if name == "asf-root" else {"OP_OK", "OP_FAILED", "UNKNOWN"}
                if name in {"asf-write", "asf-read", "asf-journal"} else {"UNKNOWN"})
    need(result in expected and (result == "UNKNOWN" or (observed if is_startup else evaluated)))
    if name in (*COMPARE, "asf-d12-bootstrap", "asf-function"):
        need((result == "EVALUATED") == evaluated)
    checked = name in {"startup", "startup-positive", "asf-credential"}
    credential = row["credential"]
    allowed_credential = {"ABSENT", "PRESENT", "UNAVAILABLE"}
    if name == "asf-credential" and not session["inputAttempted"]:
        allowed_credential = {"NOT_RUN"}
    need(credential in allowed_credential if checked else credential == "NOT_RUN")
    need(credential not in {"ABSENT", "PRESENT"} or is_startup or evaluated)
    proof = row["fileProof"]
    need(proof in {"EXACT", "MISSING", "UNEXPECTED", "UNREADABLE"} if name in {"startup", "asf-write", "asf-journal"}
         else proof == "NOT_RUN")
    rejected = row["startupIdentityRejected"]
    need(type(rejected) is bool and (name == "startup" or (row["startup"] == {} and not rejected)) and
         (not rejected or row["startup"] == {}))
    identity_fields(row["startup"])
    if not all(session[key] for key in ("stopped", "reaped", "outputClosed")):
        need(session["failure"] == "cleanup")
        return "FAIL", row
    if session["failure"] not in {None, "result_timeout", "startup_timeout", "stream_closed"}:
        return "FAIL", row
    if credential == "PRESENT" and name != "startup-positive":
        return "FAIL", row
    if rejected:
        return "FAIL", row
    if result in {"OP_FAILED", "ROOT_DENIED"}:
        return "FAIL", row
    if name == "startup":
        identity = row["startup"]
        success = (result == "STARTUP_OBSERVED" and credential == "ABSENT" and set(identity) == set(STARTUP)
                   and identity["version"] != "unavailable" and identity["edition"] == "desktop" and identity["bitness"] == 64
                   and identity["host"] == "console" and identity["stdin"] == identity["stdout"] == 0
                   and identity["root"] == "authorized" and identity["journal_write"] == identity["journal_read"] == "ok" and proof == "EXACT")
    elif name == "startup-positive":
        success = observed and credential == "PRESENT"
    elif name == "asf-credential":
        success = evaluated and credential == "ABSENT"
    elif name in {"asf-write", "asf-journal"}:
        success = result == "OP_OK" and proof == "EXACT"
    else:
        success = result in {"EVALUATED", "OP_OK"}
    return ("PASS" if success else "UNRESOLVED"), row


def project(raw, name, selector, code, env_count):
    body = libtest(raw, selector, code, ignored=True)
    payloads = [line for line in body if TEST_SEPARATOR in line]
    need(len(payloads) == 1 and payloads[0].startswith(TEST_SEPARATOR) and len(payloads[0]) <= 4096 and
         raw.count(TEST_SEPARATOR) == 1)
    return verified_observation(parse(payloads[0][len(TEST_SEPARATOR):]), name, env_count)


def differential(evidence):
    """Keep the paired comparison conditional on actual configuration and cleanup."""
    if not all(name in evidence and "configuration" in evidence[name] for name in COMPARE):
        return {"configuration": "INCOMPLETE", "case": "G", "observations": {}}
    settings = [evidence[name]["configuration"] for name in COMPARE]
    if not all(cfg == settings[0] and cfg["backend"] == "system" for cfg in settings):
        return {"configuration": "MISMATCH", "case": "G", "observations": {}}
    observations = {}
    for name in COMPARE:
        row = evidence[name]
        session = row["session"]
        complete = all(session[key] is True for key in ("inputFlushed", "reaped", "outputClosed", "stopped")) and session["queries"] == session["responses"]
        result = ("UNAVAILABLE" if not complete else "LIVE" if session["liveResult"] else "SNAPSHOT_ONLY"
                  if session["snapshotResult"] else "NO_RESULT" if session["failure"] == "result_timeout" else "UNAVAILABLE")
        observations[name] = result
    asf, direct, native = observations.values()
    if "UNAVAILABLE" in observations.values():
        case = "G"
    elif asf == "NO_RESULT" and direct != "NO_RESULT":
        case = "A"
    elif asf == direct == "NO_RESULT" and native != "NO_RESULT":
        case = "B"
    elif asf == direct == native == "NO_RESULT":
        case = "C"
    elif asf != "NO_RESULT":
        case = "D"
    else:
        case = "G"
    return {"configuration": "MATCH", "case": case, "observations": observations}
