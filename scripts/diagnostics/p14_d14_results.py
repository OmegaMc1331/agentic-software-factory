"""Admit only fixed D14 observations and preserve the first missing phase."""

import re

from ci_privacy import parse, PrivacyError
from ci_rust import ANSI, CHECKPOINT, CHECKPOINTS, DETAIL, POWERSHELL_SUCCESS, POWERSHELL_TEST, approved_observation
from p14_d14_cases import AUTO, ENV_FIELDS, ERRORS, FIELDS

ORIGINAL = POWERSHELL_TEST[2]
SELECTOR = "r14_cmdlet_observation"
MARKER = b"ASF_R14_OBSERVATION:"
NUMBER = re.compile(rb"([A-Z_]{1,24})_([0-9]{1,5})__")
PHASES = {"startup_timeout", "input_write", "operation_timeout", "stream_closed", "output_limit", "cursor_write", "subscribe"}
SETUP = {"setup", "root_denied", "profile", "launch"}
TIMES = ("readyMs", "operationMs", "cleanupMs")
FLAGS = ("parentSentinel", "rootAuthorized", "started", "inputAttempted", "inputFlushed", "projectionRejected",
         "stopped", "reaped", "outputClosed")


def need(condition):
    if not condition:
        raise PrivacyError("D14 evidence is invalid")


def bounded(value, cap):
    return type(value) is int and 0 <= value <= cap


def libtest(raw, selector, exit_code, diagnostic=False):
    lines = ANSI.sub(b"", raw).splitlines()
    test = re.escape(selector.encode("ascii"))
    report = re.compile(rb"test " + test + rb" \.\.\. (ok|FAILED)(?:, .*)?")
    totals = re.compile(rb"test result: (ok|FAILED)\. ([01]) passed; ([01]) failed; 0 ignored; 0 measured; [0-9]+ filtered out; finished in [0-9.]+s")
    rows = [match[1] for line in lines if (match := report.fullmatch(line))]
    results = [match.groups() for line in lines if (match := totals.fullmatch(line))]
    expected = (b"ok", b"1", b"0") if exit_code == 0 else (b"FAILED", b"0", b"1")
    need(exit_code in {0, 101} and rows == [expected[0]] and results == [expected] and (not diagnostic or exit_code == 0))
    header = b"---- " + selector.encode() + b" "
    body, headers, active = [], 0, False
    for line in lines:
        if line.startswith(b"---- "):
            active = line in (header + b"stdout ----", header + b"stderr ----")
            headers += int(active)
        elif line in {b"successes:", b"failures:"} or line.startswith(b"test result:"):
            active = False
        elif active:
            body.append(line)
    if diagnostic:
        need(headers == 1)
    return body


def original(raw, code):
    fields, checkpoints = {}, []
    for line in libtest(raw, ORIGINAL, code):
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
    need(fields.get("ide.ps.parent_sentinel") == 1)
    if code == 0:
        need(not checkpoints and all(fields.get("ide.ps." + key) == 1 for key in POWERSHELL_SUCCESS)
             and fields.get("ide.ps.cursor_queries") == fields.get("ide.ps.cursor_responses"))
    return ("PASS" if code == 0 else "FAIL", "ORIGINAL_ACCEPTANCE", {"test": ORIGINAL, "observations": fields, "checkpoints": checkpoints})


def pairs(rows, rules):
    need(type(rows) is list and len(rows) <= len(rules))
    seen = {}
    for pair in rows:
        need(type(pair) is list and len(pair) == 2 and type(pair[0]) is str and pair[0] in rules)
        name, value = pair
        need(name not in seen and bounded(value, rules[name]))
        # Elapsed phase receipts cannot be manufactured with a false marker.
        need(name not in {"ENTRY", "BEFORE", "RETURN", "END", "INJECTED", "IMPORT_BEGIN", "IMPORT_RETURN",
                          "INVENTORY_BEGIN", "AFTER_BEGIN", "SEARCH_OVERRIDE"} or value == 1)
        need(name not in {"ERROR", "IMPORT_ERROR", "INVENTORY_ERROR"} or value in ERRORS)
        seen[name] = value
    return seen


def console_marks(raw, rules):
    rows = []
    normalized = ANSI.sub(b"", raw)
    for prefix in re.finditer(rb"__R14_", normalized):
        match = NUMBER.match(normalized, prefix.end())
        need(match is not None and len(rows) < len(rules))
        rows.append([match[1].decode("ascii"), int(match[2])])
    return pairs(rows, rules)


def timing(value, optional=True):
    return (optional and value is None) or bounded(value, 60000)


def asf_session(raw, code, probe):
    body = libtest(raw, SELECTOR, code, diagnostic=True)
    lines = [line for line in body if line.startswith(MARKER)]
    need(len(lines) == 1 and len(lines[0]) <= 4096 and raw.count(MARKER) == 1)
    data = parse(lines[0][len(MARKER):])
    need(type(data) is dict)
    if set(data) == {"setupFailure"}:
        need(data["setupFailure"] in SETUP)
        return {}, {**data, "mode": probe.mode}
    need(set(data) == set(FLAGS) | set(TIMES) | {"mode", "failure", "live", "snapshot", "queries", "responses", "childExit"})
    need(all(type(data[key]) is bool for key in FLAGS) and all(timing(data[key]) for key in TIMES) and
         timing(data["cleanupMs"], False) and data["mode"] == probe.mode and
         (data["failure"] is None or data["failure"] in PHASES) and
         bounded(data["queries"], 65) and bounded(data["responses"], data["queries"]) and
         (data["childExit"] is None or bounded(data["childExit"], (1 << 32) - 1)))
    need(all(data[key] for key in ("parentSentinel", "rootAuthorized", "started")) and
         (not data["inputFlushed"] or data["inputAttempted"]) and
         (probe.mode == "interactive" or not data["inputAttempted"]) and
         (not data["inputAttempted"] or data["readyMs"] is not None) and
         (not data["reaped"] or data["childExit"] is not None))
    channels = [pairs(data.pop(channel), FIELDS) for channel in ("live", "snapshot")]
    live, snapshot = channels
    need(all(snapshot[key] == value for key, value in live.items() if key in snapshot) and
         (not data["projectionRejected"] or not any(channels)))
    marks = {**live, **snapshot}
    need(data["failure"] is not None or live.get("END") == 1)
    need(probe.mode != "interactive" or not marks or data["inputFlushed"])
    data["livePhaseCount"], data["snapshotPhaseCount"] = len(live), len(snapshot)
    data["liveEnd"], data["snapshotEnd"] = "END" in live, "END" in snapshot
    return marks, data


def environment(marks):
    mandatory = ENV_FIELDS.keys() | {"ENTRY", "BEFORE", "RETURN", "END", "AUTO", "VALUE"}
    need(marks.keys() <= mandatory)
    if "RETURN" not in marks:
        need("END" not in marks and "VALUE" not in marks)
        return {}
    need(marks.keys() == mandatory and marks["VALUE"] == marks["DISCOVERY_SAFE"])
    safe = (all(marks[key] == 1 for key in ("MODULEPATH", "SYSTEM", "AUTHORIZED_ROOT", "LOCALAPPDATA", "CACHE_WRITABLE"))
            and not any(marks[key] for key in ("NETWORK", "INACCESSIBLE", "UNTRUSTED", "SHADOW")))
    need(marks["CACHE_CATEGORY"] in (0, 1) and safe == bool(marks["DISCOVERY_SAFE"]))
    fields = {
        "powerShellVersion": ".".join(str(marks[field]) for field in ("MAJOR", "MINOR", "BUILD", "REVISION")),
        "powerShellDesktop": bool(marks["DESKTOP"]), "bitness": marks["BITS"], "consoleHost": bool(marks["CONSOLE"]),
        "stdinRedirected": bool(marks["INPUT_REDIRECTED"]), "stdoutRedirected": bool(marks["OUTPUT_REDIRECTED"]),
        "autoLoading": AUTO[marks["AUTO"]], "modulePathPresent": bool(marks["MODULEPATH"]), "searchRoots": marks["ROOTS"],
        "systemModuleRoot": bool(marks["SYSTEM"]), "profileModuleRoot": bool(marks["PROFILE_ROOT"]),
        "otherVersionRoot": bool(marks["OTHER_VERSION"]), "networkRoot": bool(marks["NETWORK"]),
        "inaccessibleRoot": bool(marks["INACCESSIBLE"]), "untrustedRoot": bool(marks["UNTRUSTED"]),
        "targetShadow": bool(marks["SHADOW"]), "profileDirectory": bool(marks["PROFILE"]),
        "localAppDataDisposable": bool(marks["LOCALAPPDATA"]), "cacheWritable": bool(marks["CACHE_WRITABLE"]),
        "cacheRecipe": "OWNED_LOCALAPPDATA_DEFAULT" if marks["CACHE_CATEGORY"] else "UNAVAILABLE",
        "authorizedRoot": bool(marks["AUTHORIZED_ROOT"]), "discoverySafe": safe,
    }
    need(fields["powerShellVersion"].startswith("5.1.") and marks["BITS"] == 64 and
         all(fields[key] for key in ("powerShellDesktop", "consoleHost", "stdinRedirected", "stdoutRedirected")))
    return fields


def validate_phases(marks, probe):
    allowed = {"ENTRY", "BEFORE", "RETURN", "VALUE", "ERROR", "END", "AUTO"}
    extras = {
        "trusted": {"IMPORT_BEGIN", "IMPORT_RETURN", "IMPORT_ID", "IMPORT_ERROR"},
        "inventory": {"INVENTORY_BEGIN", "BEFORE_LOADED", "AFTER_BEGIN", "AFTER_LOADED", "INVENTORY_ERROR"},
        "system-search": {"SEARCH_OVERRIDE"},
    }
    allowed |= extras.get(probe.variant, set())
    if probe.positive:
        allowed.add("INJECTED")
    need(marks.keys() <= allowed)
    dependencies = {
        "BEFORE": {"ENTRY"}, "RETURN": {"ENTRY", "BEFORE"}, "VALUE": {"ENTRY", "BEFORE", "RETURN"},
        "ERROR": {"ENTRY"}, "END": {"ENTRY"}, "IMPORT_RETURN": {"IMPORT_BEGIN"}, "IMPORT_ID": {"IMPORT_BEGIN", "IMPORT_RETURN"},
        "IMPORT_ERROR": {"IMPORT_BEGIN"}, "BEFORE_LOADED": {"INVENTORY_BEGIN"}, "AFTER_BEGIN": {"VALUE", "BEFORE_LOADED"},
        "AFTER_LOADED": {"AFTER_BEGIN"}, "INVENTORY_ERROR": {"INVENTORY_BEGIN"}, "INJECTED": {"ENTRY"},
        "SEARCH_OVERRIDE": {"ENTRY"}, "AUTO": {"ENTRY"},
    }
    need(all(required <= marks.keys() for field, required in dependencies.items() if field in marks) and
         ("END" not in marks or "VALUE" in marks or "ERROR" in marks) and
         ("BEFORE" not in marks or not probe.positive or marks.get("INJECTED") == 1) and
         ("BEFORE" not in marks or probe.variant != "trusted" or marks.get("IMPORT_ID") == 1) and
         ("BEFORE" not in marks or probe.variant != "inventory" or "BEFORE_LOADED" in marks) and
         ("BEFORE" not in marks or probe.variant != "system-search" or "SEARCH_OVERRIDE" in marks))
    if "VALUE" in marks:
        need(marks["VALUE"] < 2 or probe.operation == "lookup")


def observation(probe, marks, session, file_proof, code, problem=None):
    if "setupFailure" in session:
        return "FAIL", "SETUP_FAILURE", {"session": session}
    if probe.operation == "environment":
        config = environment(marks)
    else:
        validate_phases(marks, probe)
        config = {}
    evidence = {
        "operation": probe.operation, "command": probe.command, "mode": probe.mode, "variant": probe.variant,
        "session": session, "entered": "ENTRY" in marks, "operationAboutToExecute": "BEFORE" in marks,
        "operationReturned": "RETURN" in marks, "semanticObserved": "VALUE" in marks,
        "endObserved": "END" in marks, "positiveInjected": bool(marks.get("INJECTED", 0)),
        "exception": ERRORS.get(marks.get("ERROR")), "fileProof": file_proof,
    }
    if "AUTO" in marks:
        evidence["autoLoading"] = AUTO[marks["AUTO"]]
    if probe.variant == "trusted":
        evidence.update(importEntered="IMPORT_BEGIN" in marks, importReturned="IMPORT_RETURN" in marks,
                        importIdentity=None if "IMPORT_ID" not in marks else bool(marks["IMPORT_ID"]),
                        importError=ERRORS.get(marks.get("IMPORT_ERROR")))
    if probe.variant == "inventory":
        evidence.update(inventoryEntered="INVENTORY_BEGIN" in marks, postInventoryEntered="AFTER_BEGIN" in marks,
                        loadedBefore=marks.get("BEFORE_LOADED"), loadedAfter=marks.get("AFTER_LOADED"),
                        inventoryError=ERRORS.get(marks.get("INVENTORY_ERROR")))
    if probe.variant == "system-search":
        evidence["systemSearchAssigned"] = "SEARCH_OVERRIDE" in marks
    if probe.credential:
        evidence["credential"] = ("PRESENT" if marks["VALUE"] else "ABSENT") if "VALUE" in marks else (
            "RESULT_UNAVAILABLE" if "BEFORE" in marks else "CHECK_NOT_EXECUTED")
    if marks.get("VALUE") is not None:
        evidence["semanticValue"] = marks["VALUE"]
    evidence.update(config)
    if not all(session[key] for key in ("stopped", "reaped", "outputClosed")):
        return "FAIL", "CLEANUP_FAILURE", evidence
    if session.get("projectionRejected") or problem not in {None, "TIMEOUT"}:
        return "FAIL", "INVALID_EVIDENCE" if session.get("projectionRejected") else problem, evidence
    if evidence.get("credential") == "PRESENT" and not probe.positive:
        return "FAIL", "FILTERED_SENTINEL_PRESENT", evidence
    if marks.get("IMPORT_ID") == 0 or marks.get("VALUE") == 2:
        return "FAIL", "UNEXPECTED_MODULE_IDENTITY", evidence
    if probe.operation == "environment" and config and not config["discoverySafe"]:
        return "FAIL", "DISCOVERY_PREREQUISITE", evidence
    if "ENTRY" not in marks:
        return "UNRESOLVED", "ENTRY_NOT_OBSERVED", evidence
    if "ERROR" in marks:
        return "FAIL", "RETURNED_TYPED_ERROR", evidence
    if "RETURN" not in marks:
        if any(key in marks for key in ("BEFORE", "IMPORT_BEGIN", "INVENTORY_BEGIN")):
            return "UNRESOLVED", "ENTERED_NO_RETURN", evidence
        return "UNRESOLVED", "TIMEOUT", evidence
    if ("VALUE" not in marks or "END" not in marks or (probe.variant == "inventory" and "AFTER_LOADED" not in marks)
            or code != 0 or problem is not None):
        return "UNRESOLVED", "RESULT_UNAVAILABLE", evidence
    if marks["VALUE"] != probe.expected or (probe.file_proof and file_proof != "EXACT"):
        return "FAIL", "SEMANTIC_MISMATCH", evidence
    return "PASS", "RETURNED_SUCCESS" if probe.expected else "RETURNED_EXPECTED_FALSE", evidence
