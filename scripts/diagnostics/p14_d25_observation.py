"""Project Memory libtest results onto a fixed diagnostic vocabulary."""

import re

CASE = "safe_profile_handoff_retrieves_new_revision_without_rewriting_original_attempt"
CASES = frozenset({
    "actual_command_invocations_receive_current_revision_and_keep_prior_audit_immutable",
    "automatic_completion_extracts_once_without_corrupting_mission_on_provider_refusal",
    "explicit_synthetic_credentials_keep_core_extraction_closed",
    "extractor_cannot_receive_file_evidence_outside_its_resolved_read_policy",
    "extractor_quota_is_classified_linked_and_never_automatically_retried",
    "planner_worker_and_read_only_reviewer_receive_audited_memory_through_existing_engine",
    CASE,
})
RUNS = {
    "q11-isolated": ("baseline", ("--exact", CASE, "--show-output"), {CASE}),
    "q11-serial": ("baseline", ("--test-threads=1", "--show-output"), CASES),
    "q11-normal": ("baseline", ("--show-output",), CASES),
    "q11-inner": ("baseline", ("--exact", CASE, "--show-output", "--test-threads=1"), {CASE}),
    "d25-serial": ("diagnostic", ("--test-threads=1", "--show-output"), CASES),
}
PREFIX = b"ASF_D25_OBSERVATION:"
FIRST_ASSERTIONS = frozenset("""
Unclassified FixtureInit MemoryCreate ConfigRead ConfigAgent ConfigWrite ReopenFixture
ProfileACreate ProfileBCreate OpenCurrent BeginRun Planning PrepareStart TaskSelect
WorkerFactory ExecuteRun WorkerRegistrationRead WorkerStartupDeadline MemoryUpdateOpen
MemoryUpdate HandoffRequest GateRelease WorkerJoin WorkflowResult WorkflowCompleted
ReadWorkerSessions WorkerCount OriginalProfile ReplacementProfile OriginalUsageRead
OriginalUsageRow OriginalRevision ReplacementUsageRead ReplacementUsageRow
ReplacementRevision HandoffStateRead HandoffStateRow HandoffCompleted
""".split())
BITS = frozenset("""
fixture_initialized profile_a_created profile_b_created planning_completed prepare_start_completed
a_arrived_before_update handoff_selected_b a_process_reaped b_process_reaped
original_profile_is_a replacement_profile_is_b fixture_child_reaped
a_invoked a_arrived a_preopened a_gate_left a_result_ready
b_invoked b_arrived b_preopened b_gate_left b_result_ready
""".split())
TIMES = {"worker_registered_ms", "gate_released_ms", "workflow_completed_ms", "fixture_child_ms"}
COUNTS = frozenset("""
initial_revision updated_revision worker_sessions original_usage_rows original_revision
replacement_usage_rows replacement_revision handoff_rows a_input_revision b_input_revision
""".split())
STATE_VALUES = set("running waiting ready executing completed success succeeded failed cancelled interrupted timed_out blocked rejected other".split())
ENUMS = {"first_assertion": FIRST_ASSERTIONS, "fixture_workspace": {"removed", "remains", "probe_error", "unbound"},
         "child_supervision": {"exited", "deadline", "wait_error"},
         "workflow_result": set("returned database_busy database_error memory_error process_error agent_validation policy_error "
                                "routing_error scheduler_error cancelled_or_suspended other".split()),
         **{name: STATE_VALUES for name in ("handoff_request_state", "a_session_state", "b_session_state", "persisted_handoff_state")}}
REQUIRED_FIELDS = BITS | TIMES | COUNTS | (ENUMS.keys() - {"first_assertion"}) | {"fixture_child_exit"}
SUMMARY = re.compile(rb"test result: (ok|FAILED)\. ([0-9]{1,2}) passed; ([0-9]{1,2}) failed; "
                     rb"([0-9]{1,2}) ignored; ([0-9]{1,2}) measured; ([0-9]{1,2}) filtered out; finished in [0-9.]+s")
CASE_RESULT = re.compile(rb"test ([a-z0-9_]{1,110}) \.\.\. (ok|FAILED|ignored)")
PANIC = re.compile(rb"thread '[a-z0-9_]{1,120}'(?: \([0-9]{1,10}\))? panicked at "
                   rb"(?:[^\r\n]{0,384}[/\\])?memory_context\.rs:([0-9]{1,4}):([0-9]{1,3}):?")
Q11_SITES = (
    (50, 121, "FixtureInit"), (123, 123, "DatabaseOpen"), (188, 208, "MemoryCreate"),
    (447, 447, "FixtureInit"), (448, 448, "MemoryCreate"), (456, 456, "ConfigRead"), (457, 457, "ConfigAgent"),
    (461, 461, "ConfigWrite"), (463, 463, "ReopenFixture"), (480, 482, "ProfileACreate"), (483, 485, "ProfileBCreate"),
    (486, 486, "OpenCurrent"), (487, 489, "BeginRun"), (491, 491, "Planning"), (492, 492, "PrepareStart"),
    (493, 493, "TaskSelect"), (497, 498, "WorkerFactory"), (499, 499, "ExecuteRun"), (503, 505, "WorkerRegistrationRead"),
    (511, 511, "WorkerStartupDeadline"), (518, 518, "MemoryUpdateOpen"), (519, 520, "MemoryUpdate"),
    (522, 532, "HandoffRequest"), (533, 533, "GateRelease"), (534, 534, "WorkflowCompleted"),
    (535, 541, "ReadWorkerSessions"), (542, 542, "WorkerCount"), (543, 543, "OriginalProfile"),
    (544, 544, "ReplacementProfile"), (545, 548, "OriginalRevision"), (549, 552, "ReplacementRevision"),
    (553, 553, "HandoffCompleted"),
)


class InvalidObservation(ValueError):
    pass


def require(condition):
    if not condition:
        raise InvalidObservation()


def inventory(raw):
    lines = raw.splitlines()
    require(len(lines) == len(CASES) and set(lines) == {case.encode() + b": test" for case in CASES})
    return sorted(CASES)


def test_result(raw, expected, exit_code):
    lines = raw.splitlines()
    summaries = [match for line in lines if (match := SUMMARY.fullmatch(line))]
    require(len(summaries) == 1 and lines.count(f"running {len(expected)} test{'s' if len(expected) != 1 else ''}".encode()) == 1)
    verdict, *values = summaries[0].groups()
    passed, failed, ignored, measured, filtered = map(int, values)
    cases = [(match[1].decode(), match[2]) for line in lines if (match := CASE_RESULT.fullmatch(line))]
    require(len(cases) == len(expected) and {case for case, _ in cases} == expected and passed + failed + ignored == len(expected)
            and not measured and filtered == len(CASES) - len(expected))
    require((passed, failed, ignored) == tuple(sum(result == state for _, result in cases) for state in (b"ok", b"FAILED", b"ignored")))
    require((verdict, exit_code) == ((b"FAILED", 101) if failed else (b"ok", 0)))
    return {"passed": passed, "failed": failed, "ignored": ignored, "filtered": filtered,
            "failedCases": sorted(case for case, outcome in cases if outcome == b"FAILED")}


def diagnostic_fields(raw):
    data = {}
    for line in raw.splitlines():
        if not line.startswith(PREFIX):
            continue
        match = re.fullmatch(rb"([a-z0-9_]{1,40})=([A-Za-z0-9_-]{1,48})", line[len(PREFIX):])
        require(match is not None)
        name, value = (part.decode("ascii") for part in match.groups())
        require(name not in data)
        if name in ENUMS:
            require(value in ENUMS[name])
        else:
            require(re.fullmatch(r"(?:-1|0|[1-9][0-9]{0,5})", value))
            value = int(value)
            require((name in BITS and value in (0, 1)) or (name in TIMES and 0 <= value <= 180_000)
                    or (name in COUNTS and 0 <= value <= 9_999) or (name == "fixture_child_exit" and -1 <= value <= 255))
        data[name] = value
    return data


def baseline_assertion(raw):
    for line in raw.splitlines():
        if match := PANIC.fullmatch(line):
            number, column = map(int, match.groups())
            for start, end, checkpoint in Q11_SITES:
                if start <= number <= end:
                    return {"id": checkpoint, "sourceLine": number, "sourceColumn": column}
            return {"id": "UnmappedInnerAssertion"}
    return {"id": "InnerAssertionUnavailable"}


def verified_observation(raw, mode, exit_code):
    _, _, expected = RUNS[mode]
    results = test_result(raw, expected, exit_code)
    if mode == "q11-inner" and results["failed"]:
        results["firstAssertion"] = baseline_assertion(raw)
    if mode == "d25-serial":
        fields = diagnostic_fields(raw)
        results["observations"] = fields
        if CASE in results["failedCases"]:
            results["firstAssertion"] = {"id": fields.get("first_assertion", "InnerAssertionUnavailable")}
        else:
            require(REQUIRED_FIELDS <= fields.keys() and "first_assertion" not in fields)
            require(fields["fixture_child_reaped"] == 1 and fields["fixture_child_exit"] == 0
                    and fields["fixture_workspace"] == "removed" and fields["child_supervision"] == "exited")
    return results
