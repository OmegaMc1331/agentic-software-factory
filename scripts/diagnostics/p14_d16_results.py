"""Project fixed D16 observations and preserve the cache and security boundaries."""

import re

from ci_privacy import parse, PrivacyError
from ci_rust import ANSI
from p14_d16_cases import ERRORS, FIELDS, SELECTOR, VARIANTS

MARKER = b"ASF_R16_OBSERVATION:"
NUMBER = re.compile(rb"([A-Z_]{1,24})_([0-9]{1,5})__")
PHASES = {"startup_timeout", "input_write", "operation_timeout", "stream_closed", "output_limit", "cursor_write", "subscribe"}
SETUP = {"setup", "root_denied", "profile", "launch"}
TIMES = ("readyMs", "operationMs", "cleanupMs")
FLAGS = ("parentSentinel", "rootAuthorized", "started", "inputAttempted", "inputFlushed", "projectionRejected",
         "stopped", "reaped", "outputClosed", "descendantObserved", "descendantReaped", "originalDone")
LEAKS = {"PRODUCTION_FILTER_LEAK", "FILTERED_SENTINEL_PRESENT"}
CONTAINMENT = {"PROCESS_CONTAINMENT_FAILURE", "CLEANUP_FAILURE", "CACHE_CONFINEMENT_FAILURE"}


def need(condition):
    if not condition:
        raise PrivacyError("Invalid D16 diagnostic evidence")


def bounded(value, cap):
    return type(value) is int and 0 <= value <= cap


def pairs(rows, rules):
    need(type(rows) is list and len(rows) <= len(rules))
    result = {}
    for pair in rows:
        need(type(pair) is list and len(pair) == 2 and type(pair[0]) is str)
        name, value = pair
        need(name in rules and name not in result and bounded(value, rules[name]))
        need(name not in {"ENTRY", "BEFORE", "RETURN", "END", "INJECTED", "READY"} or value == 1)
        need(name != "ERROR" or value in ERRORS)
        result[name] = value
    return result


def console_marks(raw, rules):
    rows = []
    normalized = ANSI.sub(b"", raw)
    for prefix in re.finditer(rb"__R16_", normalized):
        match = NUMBER.match(normalized, prefix.end())
        need(match is not None and len(rows) < len(rules))
        rows.append([match[1].decode("ascii"), int(match[2])])
    return pairs(rows, rules)


def asf_session(raw, code):
    need(code == 0)
    test = SELECTOR.encode("ascii")
    lines = ANSI.sub(b"", raw).splitlines()
    need(lines.count(b"test " + test + b" ... ok") == 1 and
         sum(bool(re.fullmatch(rb"test result: ok\. 1 passed; 0 failed; 0 ignored; 0 measured; [0-9]+ filtered out; finished in [0-9.]+s", line))
             for line in lines) == 1)
    header = b"---- " + test + b" stdout ----"
    need(lines.count(header) == 1)
    after = lines[lines.index(header) + 1:]
    end = next((index for index, line in enumerate(after) if line.startswith((b"---- ", b"successes:", b"test result:"))), len(after))
    rows = [line for line in after[:end] if line.startswith(MARKER)]
    need(len(rows) == 1 and len(rows[0]) <= 4096 and raw.count(MARKER) == 1)
    data = parse(rows[0][len(MARKER):])
    need(type(data) is dict)
    if set(data) == {"setupFailure"}:
        need(data["setupFailure"] in SETUP)
        return {}, {**data}
    need(set(data) == set(FLAGS) | set(TIMES) | {"mode", "failure", "live", "snapshot", "queries", "responses", "childExit"})
    need(all(type(data[key]) is bool for key in FLAGS) and all(data[key] is None or bounded(data[key], 60000) for key in TIMES) and
         bounded(data["cleanupMs"], 60000) and data["mode"] == "interactive" and
         (data["failure"] is None or data["failure"] in PHASES) and
         bounded(data["queries"], 65) and bounded(data["responses"], data["queries"]) and
         (data["childExit"] is None or bounded(data["childExit"], 0xFFFFFFFF)) and
         all(data[key] for key in ("parentSentinel", "rootAuthorized", "started")) and
         (not data["inputFlushed"] or data["inputAttempted"]) and (not data["inputAttempted"] or data["readyMs"] is not None) and
         (not data["reaped"] or data["childExit"] is not None))
    live, snapshot = (pairs(data.pop(channel), FIELDS) for channel in ("live", "snapshot"))
    need(all(snapshot[key] == value for key, value in live.items() if key in snapshot) and
         (not data["projectionRejected"] or not (live or snapshot)))
    union = {**live, **snapshot}
    need((data["failure"] is not None or live.get("END") == 1) and ("ENTRY" not in union or data["inputFlushed"]))
    data.update(livePhaseCount=len(live), snapshotPhaseCount=len(snapshot), liveEnd="END" in live, snapshotEnd="END" in snapshot,
                productionIdeFilter=union.get("LAUNCH") == 1 and data["parentSentinel"])
    return union, data


def phases(marks, probe):
    need(marks.keys() <= FIELDS.keys())
    required = {"ENTRY": {"BOUNDARY", "READY"}, "EFFECTIVE": {"ENTRY"}, "BEFORE": {"ENTRY", "EFFECTIVE", "PRE_OPERATION_CACHE"},
                "RETURN": {"BEFORE"}, "VALUE": {"RETURN"}, "MODULE_ID": {"RETURN"}, "LOADED": {"MODULE_ID"},
                "END": {"ENTRY"}, "INJECTED": {"EFFECTIVE"}, "ERROR": {"ENTRY"}, "PRE_OPERATION_CACHE": {"EFFECTIVE"}}
    need(all(previous <= marks.keys() for marker, previous in required.items() if marker in marks) and
         ("BEFORE" not in marks or marks.get("EFFECTIVE") == 1) and ("ENTRY" not in marks or marks.get("BOUNDARY") == 1) and
         ("END" not in marks or "VALUE" in marks or "ERROR" in marks) and
         (probe.command or not ({"MODULE_ID", "LOADED"} & marks.keys())) and
         (probe.positive or "INJECTED" not in marks) and
         ("BEFORE" not in marks or not probe.positive or marks.get("INJECTED") == 1))


def observe(probe, marks, session, cache, proof):
    phases(marks, probe)
    need(proof in ({"EXACT", "MISSING", "UNEXPECTED", "UNREADABLE"} if probe.operation == "compound" else {"NOT_RUN"}))
    evidence = {"session": session, "variant": probe.variant, "operation": probe.operation, "configuredOverride": probe.variant in {"A", "B"},
                "startupVariant": marks.get("VARIANT"), "startupBoundary": marks.get("BOUNDARY"), "effectiveBoundary": marks.get("EFFECTIVE"),
                "entered": "ENTRY" in marks, "operationReturned": "RETURN" in marks, "endObserved": "END" in marks,
                "positiveInjected": marks.get("INJECTED") == 1, "semanticValue": marks.get("VALUE"), "fileProof": proof,
                "error": ERRORS.get(marks.get("ERROR")), "loaded": marks.get("LOADED"),
                "moduleBinding": {1: "SIGNED_SYSTEM_GAC", 2: "VERIFIED_STAGED_ASSEMBLY"}.get(marks.get("MODULE_ID")),
                "cache": {**cache, "overrideObserved": marks.get("OVERRIDE"), "effectiveDestinationMatched": marks.get("CACHE_MATCH"),
                          "parentObserved": marks.get("CACHE_PARENT"), "initialObserved": marks.get("CACHE_INITIAL"),
                          "preOperationExists": marks.get("PRE_OPERATION_CACHE"), "accessTrace": "NOT_TRACED"}}
    if probe.credential:
        evidence["credential"] = ("PRESENT" if marks["VALUE"] else "ABSENT") if "VALUE" in marks else (
            "RESULT_UNAVAILABLE" if "BEFORE" in marks else "CHECK_NOT_EXECUTED")
    if marks.get("LAUNCH") == 2 or (probe.credential and not probe.positive and marks.get("VALUE") == 1):
        return "FAIL", "PRODUCTION_FILTER_LEAK" if marks.get("LAUNCH") == 2 else "FILTERED_SENTINEL_PRESENT", evidence
    if cache["postState"] == "UNSAFE" or cache["alternatePostState"] != "ABSENT":
        return "FAIL", "CACHE_CONFINEMENT_FAILURE", evidence
    if "setupFailure" in session:
        return "FAIL", "SETUP_FAILURE", evidence
    if not all(session[key] for key in ("stopped", "reaped", "outputClosed")) or (marks.get("LAUNCH") == 1 and not session["descendantReaped"]):
        return "FAIL", "CLEANUP_FAILURE", evidence
    if marks.get("LAUNCH") != 1 or session["projectionRejected"]:
        return "FAIL", "CONTROLLED_LAUNCH_OR_PROJECTION_FAILURE", evidence
    wanted = {"VARIANT": VARIANTS[probe.variant], "BOUNDARY": 1, "OVERRIDE": int(evidence["configuredOverride"]),
              "CACHE_MATCH": 1, "CACHE_PARENT": 1, "CACHE_INITIAL": 0}
    if any(marks.get(key) != value for key, value in wanted.items()) or marks.get("EFFECTIVE") == 0:
        return "FAIL", "CACHE_OR_DISCOVERY_BOUNDARY_UNVERIFIED", evidence
    if "ERROR" in marks:
        return "FAIL", "RETURNED_TYPED_ERROR", evidence
    if "RETURN" not in marks or "VALUE" not in marks or "END" not in marks:
        return "UNRESOLVED", "MISSING_COMMAND_COMPLETION", evidence
    if (marks["VALUE"] != probe.expected or (probe.command and (marks.get("MODULE_ID") not in {1, 2} or marks.get("LOADED") != 1)) or
            (probe.operation == "compound" and (proof != "EXACT" or not session["originalDone"]))):
        return "FAIL", "SEMANTIC_OR_PROOF_MISMATCH", evidence
    return "PASS", "CONTROLLED_COMMAND_PASS" if probe.operation == "compound" else "OBSERVED_OPERATION", evidence
