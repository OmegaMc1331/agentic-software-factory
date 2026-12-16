"""Project private command diagnostics onto a small public schema."""

import re

from ci_capture import MAX_LOG
from ci_privacy import JSON_LIMIT, PrivacyError, bounded_read, digest, parse
from ci_python import checkout_contracts, contract_details, contract_selector
from ci_rust import CargoDiagnostics
from run import MODES, ROOT


ANSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
RUST = re.compile(rb"(?m)^test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored;")
VITEST = re.compile(rb"(?m)^[ \t]*Tests[ \t]+(.+)$")
TAP_HEADER = b"TAP version 13"
TAP_COUNTERS = (b"tests", b"suites", b"pass", b"fail", b"cancelled", b"skipped", b"todo")
TAP_RECORD = re.compile(rb"( *)(ok|not ok) ([0-9]{1,7}) - (.*)")
TAP_PLAN = re.compile(rb"( *)1\.\.([0-9]{1,7})")
TAP_DIRECTIVE = re.compile(rb" # (SKIP|TODO)(?:[ \t].*)?$")
TAP_CANCELLED = {b"cancelledByParent", b"testAborted", b"testTimeoutFailure"}
FRONTEND_CASES = 576
EMBEDDED_CASES = 179
INTEL_EMBEDDED_SECONDS = 14_400
SUPERVISOR_ALLOWANCE = 60
PROBLEMS = {"TIMEOUT", "INTERRUPTED", "OUTPUT_LIMIT", "SCREENING_ERROR"}
RESOURCE = re.compile(rb"ENOSPC|no space left on device|cannot allocate memory|out of memory|disk full|paging file is too small", re.I)
COMPILE = re.compile(rb"could not compile|linking with .+ failed|error\[E\d{4}\]", re.I)


def count(value):
    if type(value) is not int or not 0 <= value <= 10_000_000:
        raise PrivacyError("Malformed diagnostic count")
    return value


def classify(raw, default):
    if RESOURCE.search(raw):
        return "RESOURCE_EXHAUSTION"
    if COMPILE.search(raw):
        return "BUILD_FAILURE"
    return default


def tap_records(lines):
    """Reconcile the pinned Node reporter's plans, outcomes and suite records."""
    numbers, plans = {}, set()
    outcomes = dict.fromkeys(TAP_COUNTERS, 0)
    suite_failed = False
    records = iter(lines)
    for line in records:
        if plan := TAP_PLAN.fullmatch(line):
            indent, size = plan.groups()
            level, remainder = divmod(len(indent), 4)
            if remainder or not level or level in plans or numbers.get(level, 0) != int(size):
                raise PrivacyError("Invalid nested TAP plan")
            plans.add(level)
            continue
        record = TAP_RECORD.fullmatch(line)
        if not record:
            if line.lstrip(b" ").startswith((b"Bail out!", b"TAP version ", b"1..", b"ok ", b"not ok ")) or any(
                line.startswith(b"# " + field + b" ") for field in TAP_COUNTERS
            ):
                raise PrivacyError("Ambiguous TAP results")
            continue
        indent, status, number, name = record.groups()
        level, remainder = divmod(len(indent), 4)
        if (remainder or level in plans or int(number) != numbers.get(level, 0) + 1
                or any(child > level + 1 for child in numbers)):
            raise PrivacyError("Invalid TAP result sequence")
        if numbers.pop(level + 1, 0) and level + 1 not in plans:
            raise PrivacyError("Incomplete nested TAP records")
        plans.discard(level + 1)
        numbers[level] = int(number)

        prefix = indent + b"  "
        if next(records, None) != prefix + b"---":
            raise PrivacyError("Missing TAP result diagnostics")
        kinds, failures = [], []
        for field in records:
            if field == prefix + b"...":
                break
            if not field.startswith(prefix):
                raise PrivacyError("Incomplete TAP result diagnostics")
            if match := re.fullmatch(prefix + rb"type: '(test|suite)'", field):
                kinds.append(match[1])
            if match := re.fullmatch(prefix + rb"failureType: '([a-zA-Z]+)'", field):
                failures.append(match[1])
        else:
            raise PrivacyError("Incomplete TAP result diagnostics")
        if len(kinds) != 1 or len(failures) != (status == b"not ok"):
            raise PrivacyError("Ambiguous TAP result diagnostics")

        directive = TAP_DIRECTIVE.search(name)
        if kinds[0] == b"suite":
            outcomes[b"suites"] += 1
            suite_failed |= status == b"not ok" and not directive
        else:
            if directive:
                field = {b"SKIP": b"skipped", b"TODO": b"todo"}[directive[1]]
            elif status == b"ok":
                field = b"pass"
            else:
                field = b"cancelled" if failures and failures[0] in TAP_CANCELLED else b"fail"
            outcomes[field] += 1
            outcomes[b"tests"] += 1
    if set(numbers) != {0} or plans:
        raise PrivacyError("Incomplete TAP result sequence")
    return numbers[0], outcomes, suite_failed


def tap_counts(raw, exit_code):
    lines = raw.splitlines()
    if not raw.endswith(b"\n") or lines.count(TAP_HEADER) != 1:
        raise PrivacyError("Missing or incomplete Node TAP report")
    header = lines.index(TAP_HEADER)
    while lines and not lines[-1]:
        lines.pop()
    aggregate = len(lines) - len(TAP_COUNTERS) - 2
    if aggregate <= header:
        raise PrivacyError("Missing Node TAP aggregate")
    plan = re.fullmatch(rb"1\.\.([0-9]{1,7})", lines[aggregate])
    if not plan or not re.fullmatch(rb"# duration_ms [0-9]+(?:\.[0-9]+)?", lines[-1]):
        raise PrivacyError("Missing Node TAP plan or final duration")
    totals = {}
    for key, line in zip(TAP_COUNTERS, lines[aggregate + 1:-1], strict=True):
        match = re.fullmatch(rb"# " + key + rb" ([0-9]{1,7})", line)
        if not match:
            raise PrivacyError("Malformed Node TAP aggregate")
        totals[key] = count(int(match[1]))
    top_level, observed, suite_failed = tap_records(lines[header + 1:aggregate])
    if int(plan[1]) != top_level or totals != observed:
        raise PrivacyError("Contradictory Node TAP aggregate")
    failed = bool(totals[b"fail"] or totals[b"cancelled"] or suite_failed)
    if failed != bool(exit_code):
        raise PrivacyError("Inconsistent Node TAP process exit")
    return {"tests": totals[b"tests"], "suites": totals[b"suites"], "passed": totals[b"pass"],
            "failed": totals[b"fail"], "ignored": totals[b"skipped"],
            "cancelled": totals[b"cancelled"], "todo": totals[b"todo"]}


def test_counts(command, raw, exit_code, *, require_tap=False):
    raw = ANSI.sub(b"", raw)
    if command[:2] == ["cargo", "test"]:
        rows = RUST.findall(raw)
        if rows:
            totals = [count(sum(int(n) for n in column)) for column in zip(*rows)]
        elif exit_code:
            return {}
        else:
            raise PrivacyError("Missing cargo test results")
    elif command == ["npm", "test"]:
        if require_tap or TAP_HEADER in raw.splitlines():
            return tap_counts(raw, exit_code)
        # Retain the reader for legacy Vitest results outside the active gate.
        lines = VITEST.findall(raw)
        if not lines and exit_code:
            return {}
        if len(lines) != 1:
            raise PrivacyError("Missing or ambiguous frontend test results")
        totals = []
        for outcome in (b"passed", b"failed", b"skipped"):
            values = re.findall(rb"(\d+) " + outcome + rb"\b", lines[0])
            if len(values) > 1:
                raise PrivacyError("Ambiguous frontend test count")
            totals.append(count(int(values[0])) if values else 0)
        if not sum(totals):
            raise PrivacyError("Empty frontend test result")
    else:
        return {}
    return dict(zip(("passed", "failed", "ignored"), totals)) | {"tests": sum(totals)}


def mode_details(folder, mode, source, exit_code, kind, targets=None, *, intel_embedded=False):
    record = parse(bounded_read(folder / f"{mode}-results.json", JSON_LIMIT))
    rows = record["commands"]
    commands = MODES[mode]
    embedded = mode == "embedded-tests"
    if (record["sourceCommit"] != source or record["testId"] != mode or type(rows) is not list
            or len(rows) > len(commands)
            or (not exit_code and (record["result"] != "PASS" or record.get("sourceUnchanged") is not True
                                   or len(rows) != len(commands)))):
        raise PrivacyError("Invalid qualification receipt")
    details = []
    problem = None
    for index, row in enumerate(rows):
        raw = bounded_read(folder / f"{mode}-{index + 1}.log", MAX_LOG)
        argv = commands[index]
        status = row["exit"]
        if row["argv"] != argv or row["sha256"] != digest(raw) or type(status) is not int:
            raise PrivacyError("Invalid private command record")
        capture_problem = row.get("captureProblem")
        if embedded and (targets is None or "captureProblem" not in row
                         or (capture_problem is not None and capture_problem not in PROBLEMS)):
            raise PrivacyError("Invalid embedded capture")
        # A stopped capture can have a zero child exit. Only a failed driver
        # may report partial diagnostics or time spent cleaning up that child.
        stopped = bool(embedded and exit_code and record["result"] == "FAIL"
                       and capture_problem in {"TIMEOUT", "INTERRUPTED", "OUTPUT_LIMIT"})
        diagnostic = {}
        if targets is not None:
            cargo = CargoDiagnostics(ROOT, targets, argv).accept(raw, partial=bool(capture_problem))
            diagnostic = cargo.fields()
            if "--no-run" in argv and not status and not cargo.build_complete:
                raise PrivacyError("Missing successful Cargo compile receipt")
            if argv[:2] == ["cargo", "test"] and "--no-run" not in argv:
                if not status and not stopped and (not cargo.completed_suites or cargo.expected is not None
                                                   or cargo.totals["failed"] or cargo.launch_observed):
                    raise PrivacyError("Incomplete cargo test execution")
                parsed = {**cargo.totals, "tests": sum(cargo.totals.values())} if cargo.completed_suites else {}
            else:
                parsed = {}
        else:
            parsed = test_counts(argv, raw, status, require_tap=mode == "frontend-tests")
        seconds = count_duration(row["durationSeconds"], intel_embedded=embedded and intel_embedded, cleanup=stopped)
        item = {"commandIndex": index + 1, "exit": status, "seconds": seconds, **parsed, **diagnostic}
        contract_problem = None
        selector = contract_selector(argv) if mode == "contracts" else None
        if selector:
            observed, contract_problem = contract_details(ANSI.sub(b"", raw), checkout_contracts(ROOT, selector),
                                                          None if row.get("captureProblem") else status)
            item.update(observed)
        elif mode == "contracts" and not status:
            found = re.search(rb"(?m)^# tests (\d+)\b", ANSI.sub(b"", raw))
            item["tests"] = count(int(found[1])) if found else 0
        elif embedded and not status and not stopped and (
            parsed["tests"] != EMBEDDED_CASES or parsed["passed"] != EMBEDDED_CASES
        ):
            contract_problem = "INCOMPLETE_EVIDENCE"
        elif mode == "frontend-tests" and not status and (
            parsed["tests"] != FRONTEND_CASES or parsed["passed"] != FRONTEND_CASES
        ):
            contract_problem = "INCOMPLETE_EVIDENCE"
        if capture_problem in PROBLEMS or status or parsed.get("failed") or contract_problem:
            problem = capture_problem if capture_problem in PROBLEMS else (
                contract_problem or ("TEST_FAILURE" if parsed.get("failed") else classify(raw, kind))
            )
            item["failureCategory"] = problem
        if not exit_code and problem and problem != "INCOMPLETE_EVIDENCE":
            raise PrivacyError("Inconsistent successful driver result")
        details.append(item)
    return {"commands": details}, problem


def count_duration(value, *, intel_embedded=False, cleanup=False):
    limit = 10_000
    if intel_embedded is True:
        limit = INTEL_EMBEDDED_SECONDS + (SUPERVISOR_ALLOWANCE if cleanup is True else 0)
    if type(value) not in {int, float} or not 0 <= value <= limit:
        raise PrivacyError("Invalid command duration")
    return round(value, 3)


KEYBOARD_CASE = "A11Y keyboard-only project, editor, settings, conversation and notification journey"
KEYBOARD_STAGES = frozenset((
    "palette_activation", "palette_focus", "palette_query", "palette_selection", "project_switch",
    "quick_open_search", "root_ready", "result_selection", "editor_focus", "editor_input",
    "disk_save", "editor_tab_mode", "settings_search", "settings_category", "settings_category_focus",
    "preference_update", "save_focus_restore", "conversation_create", "composer_focus",
    "project_return", "notification_navigation",
))
KEYBOARD_ROLES = {"search", "editor", "result", "settings", "button", "composer", "none"}
KEYBOARD_ACTIONS = {"switch_project", "quick_open", "settings", "conversation", "return_project", "notifications", "none"}
TARGET_LOSS = {"page_closed", "page_crashed", "context_closed", "browser_disconnected"}


def keyboard_projection(test):
    if test.get("name") != KEYBOARD_CASE or type(test.get("error")) is not dict:
        return None
    item = test["error"].get("keyboard")
    if (type(item) is dict and set(item) == {"checkpoint", "role", "action", "focusReached", "tabCount"}
            and all(type(item[key]) is str for key in ("checkpoint", "role", "action"))
            and item["checkpoint"] in KEYBOARD_STAGES and item["role"] in KEYBOARD_ROLES
            and item["action"] in KEYBOARD_ACTIONS and type(item["focusReached"]) is bool
            and type(item["tabCount"]) is int and 0 <= item["tabCount"] <= 180):
        return item
    return None


def browser_details(file, exit_code, firefox_journey=None):
    receipt = parse(bounded_read(file, JSON_LIMIT))
    states = [test["status"] for test in receipt["tests"]]
    if any(state not in {"PASS", "FAILED"} for state in states):
        raise PrivacyError("Unknown browser test status")
    if not exit_code and (not states or "FAILED" in states or receipt["status"] != "PASS"
                          or receipt["cleanup"]["ownedServerExited"] is not True or receipt["screenshots"]):
        raise PrivacyError("Incomplete public browser test")
    details = {"tests": count(len(states)), "passed": states.count("PASS"), "failed": states.count("FAILED"), "ignored": 0}
    if "FAILED" in states:
        details["failedTestIndex"] = states.index("FAILED") + 1
        if keyboard := keyboard_projection(receipt["tests"][details["failedTestIndex"] - 1]):
            details["keyboard"] = keyboard
    failure = receipt.get("error")
    if type(failure) is dict and failure.get("code") in {
        "HTTP_STATUS", "BROWSER_ASSERTION", "BROWSER_EXECUTION", "BROWSER_TARGET_LOST", "STAGED_BINARY_REJECTED",
    }:
        details["assertionCode"] = failure["code"]
        actual = failure.get("actual")
        if failure["code"] == "HTTP_STATUS" and type(actual) is int and 100 <= actual <= 599:
            details["httpStatus"] = actual
        lifecycle = failure.get("lifecycle")
        if failure["code"] == "BROWSER_TARGET_LOST" and type(lifecycle) is str and lifecycle in TARGET_LOSS:
            details["browserTargetLoss"] = lifecycle
    if firefox_journey is not None:
        browser = receipt.get("browser")
        locked = browser == {"engine": "firefox", "version": "157.0"} and receipt.get("playwrightVersion") == "1.64.1"
        expected = 11 if firefox_journey == "full" else 3
        checkpoints = receipt.get("keyboardCheckpoints")
        if (receipt.get("journey") != firefox_journey or type(checkpoints) is not list
                or len(checkpoints) > len(KEYBOARD_STAGES)
                or any(type(item) is not str or item not in KEYBOARD_STAGES for item in checkpoints)
                or len(checkpoints) != len(set(checkpoints))):
            raise PrivacyError("Unexpected diagnostic browser report")
        if not exit_code and (not locked or len(states) != expected or receipt.get("browserTargetLoss") is not None
                              or receipt["tests"][-1]["name"] != KEYBOARD_CASE
                              or set(checkpoints) != KEYBOARD_STAGES):
            raise PrivacyError("Incomplete locked Firefox journey")
        details.update(journey=firefox_journey, keyboardCheckpoints=checkpoints)
        if locked:
            details.update(engine="firefox", browserVersion="157.0", playwrightVersion="1.64.1")
    return details


def smoke_details(file, source, exit_code):
    receipt = parse(bounded_read(file, JSON_LIMIT))
    if receipt["sourceCommit"] != source or (not exit_code and receipt["result"] != "PASS"):
        raise PrivacyError("Invalid smoke receipt")
    return {"checks": count(len(receipt["checks"])), "embeddedAssets": count(receipt.get("verifiedEmbeddedAssets", 0))}
