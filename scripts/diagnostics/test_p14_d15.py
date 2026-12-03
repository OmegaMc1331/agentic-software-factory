"""D15 projection, dependency scheduling and native disposable-fixture contracts."""

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

import p14_d15 as d
from p14_d15_cases import mark
from p14_d15_results import console_marks, observation
from p14_d15_roots import ROOT_FIELDS, root
from r15_trust import canonical, component


def row(name, state="PASS", classification="VERIFIED"):
    return {"step": name, "state": state, "classification": classification, "exit": 0, "evidence": {}}


def prerequisites():
    return {
        "historical-audit": row("historical-audit", "FAIL", "HISTORICAL_DISCOVERY_REJECTED"),
        d.ASF.step: row(d.ASF.step),
        **{name: row(name) for name in d.BOUNDARIES.values()},
    }


class SecurityScheduling(unittest.TestCase):
    def test_historical_rejection_keeps_both_controlled_scopes_reachable(self):
        for probe in d.PROBES[:-1]:
            with self.subTest(probe=probe.name):
                self.assertIsNone(d.blocked(probe, prerequisites()))

    def test_failed_boundary_blocks_its_consumers_only(self):
        for scope, name in d.BOUNDARIES.items():
            prior = prerequisites()
            prior[name] = row(name, "FAIL", "CONTROLLED_BOUNDARY_FAILED")
            for probe in d.PROBES[:-1]:
                with self.subTest(scope=scope, probe=probe.name):
                    self.assertEqual(d.blocked(probe, prior), "CONTROLLED_ENVIRONMENT_PREREQUISITE" if probe.scope == scope else None)

    def test_failed_probe_build_blocks_interactive_but_ordinary_is_independent(self):
        prior = prerequisites()
        prior[d.ASF.step] = row(d.ASF.step, "FAIL", "COMPILATION_FAILURE")
        self.assertEqual(d.blocked(d.BY_NAME["asf-expression"], prior), "BUILD_OR_EXECUTABLE_PROVENANCE")
        self.assertIsNone(d.blocked(d.BY_NAME["ordinary-provider"], prior))

    def test_reported_leak_blocks_every_dependent_probe(self):
        for leak in d.LEAKS:
            prior = {**prerequisites(), "dotnet-filtered": row("dotnet-filtered", "FAIL", leak)}
            self.assertTrue(all(d.blocked(probe, prior) == "SECURITY_CREDENTIAL_FILTER" for probe in d.PROBES))

    def test_runtime_search_rejection_invalidates_only_related_scope(self):
        prior = {**prerequisites(), "provider-filtered": row("provider-filtered", "FAIL", "CONTROLLED_BOUNDARY_FAILED")}
        self.assertEqual(d.blocked(d.BY_NAME["ordinary-provider"], prior), "CONTROLLED_SCOPE_INVALIDATED")
        self.assertIsNone(d.blocked(d.BY_NAME["dotnet-file-write"], prior))

    def test_shared_containment_failure_blocks_both_scopes(self):
        prior = {**prerequisites(), "dotnet-filtered": row("dotnet-filtered", "FAIL", "DESCENDANT_CLEANUP_UNVERIFIED")}
        self.assertTrue(all(d.blocked(probe, prior) == "SECURITY_PROCESS_CONTAINMENT" for probe in d.PROBES))

    def test_unrelated_cmdlet_error_does_not_block_independent_reads(self):
        prior = {**prerequisites(), "cmdlet-file-write": row("cmdlet-file-write", "FAIL", "RETURNED_TYPED_ERROR")}
        self.assertIsNone(d.blocked(d.BY_NAME["cmdlet-file-read"], prior))
        self.assertIsNone(d.blocked(d.BY_NAME["dotnet-file-read"], prior))

    def test_controlled_acceptance_requires_credential_controls(self):
        prior = {**prerequisites(), **{name: row(name) for name in d.CREDENTIALS}}
        self.assertIsNone(d.blocked(d.BY_NAME["controlled-acceptance"], prior))
        prior["provider-positive"] = row("provider-positive", "FAIL", "RETURNED_TYPED_ERROR")
        self.assertEqual(d.blocked(d.BY_NAME["controlled-acceptance"], prior), "CREDENTIAL_EVIDENCE_PREREQUISITE")

    def test_absent_required_receipts_never_pass(self):
        self.assertEqual(d.summarize([], d.PRODUCT)["aggregate"], "FAIL")

    def test_exact_published_budget_and_receipt_ceiling(self):
        self.assertEqual(len(d.EXPECTED), len(set(d.EXPECTED)))
        self.assertEqual(len(d.EXPECTED), 29)
        wall = sum(build.seconds for build in d.BUILDS) + (len(d.PROBES) + len(d.BOUNDARIES) + 1) * d.PROBE_SECONDS + 15 + d.ORIGINAL_SECONDS
        self.assertLessEqual(wall, d.DRIVER_SECONDS)

    def test_rejects_non_creation_events(self):
        sha, zero = "a" * 40, "0" * 40
        event = {"ref": d.REF, "after": sha, "before": zero, "created": True, "forced": False, "deleted": False,
                 "repository": {"id": d.REPO_ID}}
        env = {"GITHUB_RUN_ID": "1", "GITHUB_REPOSITORY_ID": str(d.REPO_ID), "GITHUB_REF": d.REF, "GITHUB_SHA": sha,
               "GITHUB_EVENT_NAME": "push", "GITHUB_JOB": "windows", "GITHUB_RUN_ATTEMPT": "1",
               "GITHUB_WORKFLOW_REF": f"{d.REPO}/{d.WORKFLOW}@{d.REF}"}
        self.assertEqual(d.verify_event(sha, env, event)["attempt"], 1)
        for replacement in ({"forced": True}, {"before": sha}, {"created": False}, {"deleted": True}, {"ref": "refs/heads/main"}):
            with self.assertRaises(ValueError):
                d.verify_event(sha, env, {**event, **replacement})


class SafeEvidence(unittest.TestCase):
    def test_echo_is_not_an_observation(self):
        self.assertEqual(console_marks(mark("ENTRY").encode(), d.FIELDS), {})

    def test_rejects_arbitrary_and_malformed_diagnostics(self):
        for invalid in (b"__R15_PROBE_1__", b"__R15_MODULE_ID_3__", b"__R15_VALUE_sensitive-value__", b"__R15_ENTRY_1____R15_ENTRY_1__"):
            with self.assertRaises(ValueError):
                console_marks(invalid, d.FIELDS)

    def test_root_ordinal_and_compound_reasons_are_reconciled(self):
        data = dict.fromkeys(ROOT_FIELDS, 0)
        data.update(ordinal=1, category=5, absolute=1, existence=1, object=1, locality=1, canonical=1,
                    entries=1, scanned=1, shadow=1, childReparse=1, mask=32 + 64 + 128)
        self.assertEqual(root(tuple(data.values()), 1)["reasons"],
                         ["NON_MACHINE_ROOT_POPULATED", "CHILD_REPARSE_POINT", "TARGET_MODULE_SHADOW"])
        with self.assertRaises(ValueError):
            root(tuple(data.values()), 2)
        for changed in ({"mask": 0}, {"mask": 32}, {"category": 9}, {"childReparse": 0}, {"scanned": 2}):
            with self.assertRaises(ValueError):
                root(tuple({**data, **changed}.values()), 1)

    def test_access_failure_is_a_separate_typed_boundary(self):
        data = dict.fromkeys(ROOT_FIELDS, 0)
        data.update(ordinal=1, category=8, absolute=1, canonical=1, mask=256)
        self.assertEqual(root(tuple(data.values()), 1)["reasons"], ["ACCESS_FAILURE"])

    def test_successful_process_exit_does_not_prove_return(self):
        probe = d.BY_NAME["ordinary-provider"]
        marks = {"BOUNDARY": 1, "READY": 1, "ENTRY": 1, "EFFECTIVE": 1, "BEFORE": 1}
        session = dict.fromkeys(("stopped", "reaped", "outputClosed"), True)
        result = observation(probe, marks, session, "NOT_RUN", 0, "TIMEOUT")
        self.assertEqual(result[:2], ("UNRESOLVED", "ENTERED_NO_RETURN"))

    def test_returned_credential_leak_survives_failed_binding_observation(self):
        probe = d.BY_NAME["ordinary-provider"]
        marks = {"READY": 1, "BOUNDARY": 1, "ENTRY": 1, "EFFECTIVE": 1, "BEFORE": 1,
                 "AUTO": 1, "RETURN": 1, "VALUE": 1, "ERROR": 5, "END": 1}
        session = dict.fromkeys(("stopped", "reaped", "outputClosed"), True)
        self.assertEqual(observation(probe, marks, session, "NOT_RUN", 0)[:2], ("FAIL", "FILTERED_SENTINEL_PRESENT"))

    def test_rejects_return_without_effective_boundary(self):
        probe = d.BY_NAME["ordinary-provider"]
        marks = {"READY": 1, "BOUNDARY": 1, "ENTRY": 1, "BEFORE": 1, "RETURN": 1, "MODULE_ID": 1, "VALUE": 0}
        with self.assertRaises(ValueError):
            observation(probe, marks, {}, "NOT_RUN", 0)


@unittest.skipUnless(os.name == "nt", "Windows native controls")
class NativeFixtures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory(prefix="asf-r15-negative-")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.folder = Path(cls.temp.name).resolve()
        cls.lane = d.Lane({}, d.ROOT, cls.folder, offline=True, emit=lambda line: None)
        assert cls.lane.host()["state"] == "PASS"
        cls.system, cls.machine = cls.folder / "system", cls.folder / "machine"
        cls.system.mkdir()
        cls.machine.mkdir()
        cls.profile = cls.folder / "synthetic-profile"
        cls.profile.mkdir()
        (cls.machine / "ordinary-synthetic-child").mkdir()
        cls.ordinal = 0

    def inspect(self, paths, *, full=False):
        self.__class__.ordinal += 1
        _, project, cache, parent = self.lane.fixture(f"root-fixture-{self.ordinal}")
        parent["USERPROFILE"] = str(self.profile)
        argv = [str(self.lane.native.shell.path), "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
                str(d.ROOT / "scripts/diagnostics/r15_environment.ps1"), str(project), str(self.system), str(self.machine),
                str(cache), "-SyntheticRoots", ";".join(map(str, paths))]
        code, _, raw, problem = d.capture(argv, root=project, env=self.lane.filtered(parent), ceiling=10, limit=65536, progress=lambda _: None)
        self.assertEqual((code, problem), (0, None))
        result = d.classify(raw)
        if full:
            return result, raw
        return result

    def test_verified_system_approved_machine_empty_and_missing(self):
        empty = self.folder / "empty-entry"
        empty.mkdir()
        other = self.folder / "PowerShell/7/Modules"
        result = self.inspect((self.system, self.machine, empty, self.folder / "missing-entry", self.profile / "Modules", other))
        rows = result["roots"]
        self.assertTrue(result["d14Predicate"]["discoverySafe"])
        self.assertEqual([item["category"] for item in rows],
                         ["VERIFIED_SYSTEM_MODULE_ROOT", "EXPECTED_MACHINE_MODULE_ROOT", "OTHER_LOCAL_ROOT", "OTHER_LOCAL_ROOT",
                          "PROFILE_MODULE_ROOT", "OTHER_POWERSHELL_VERSION_ROOT"])
        self.assertEqual([item["entryCount"] for item in rows], [0, 1, 0, 0, 0, 0])
        self.assertEqual(rows[-1]["existence"], "MISSING")
        self.assertFalse(d.eligible_original(result))

    def test_populated_nonmachine_non_directory_invalid_and_network(self):
        populated = self.folder / "populated-entry"
        populated.mkdir()
        data = populated / "synthetic-entry.txt"
        data.write_bytes(b"fixture")
        network = chr(92) * 2 + "invalid.example" + chr(92) + "synthetic"
        malformed = self.folder.drive + chr(92) + "invalid<entry"
        result = self.inspect((self.system, populated, data, "relative-synthetic", network, malformed))
        self.assertFalse(result["d14Predicate"]["discoverySafe"])
        self.assertTrue(result["d14Predicate"]["untrustedRoot"])
        self.assertEqual([item["reasons"] for item in result["roots"][1:]],
                         [["NON_MACHINE_ROOT_POPULATED"], ["NON_DIRECTORY"], ["NON_ABSOLUTE_PATH"], ["NETWORK_LOCATION"],
                          ["CANONICALIZATION_FAILURE"]])

    def test_link_checks_report_root_ancestor_and_child(self):
        holder = self.folder / "link-fixtures"
        target = holder / "destination"
        target.mkdir(parents=True)
        (target / "exists").mkdir()
        parked = holder / "linked"
        result = subprocess.run([os.environ["COMSPEC"], "/d", "/c", "mklink /J linked destination"], cwd=holder,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        if result.returncode:
            self.skipTest("Disposable Windows junction creation unavailable")
        try:
            self.assertTrue(parked.is_junction() and parked.resolve(strict=True) == target)
            value = self.inspect((self.system, parked, parked / "exists", holder))
            self.assertEqual([item["reasons"] for item in value["roots"][1:]],
                             [["ROOT_REPARSE_POINT"], ["ANCESTOR_REPARSE_POINT"],
                              ["NON_MACHINE_ROOT_POPULATED", "CHILD_REPARSE_POINT"]])
        finally:
            self.assertTrue(parked.is_junction() and parked.resolve(strict=True) == target)
            parked.rmdir()

    def test_shadow_and_entry_limit_and_inconsistent_aggregate(self):
        crowded = self.folder / "crowded"
        crowded.mkdir()
        (crowded / "Microsoft.PowerShell.Management").mkdir()
        for index in range(257):
            (crowded / f"synthetic-{index:03d}").touch()
        result, raw = self.inspect((self.system, crowded), full=True)
        record = result["roots"][1]
        self.assertIn("ENUMERATION_LIMIT", record["reasons"])
        self.assertIn("TARGET_MODULE_SHADOW", record["reasons"])
        self.assertEqual(record["entryCount"], 256)
        with self.assertRaises(ValueError):
            d.classify(raw.replace(b"__R15_UNTRUSTED_1__", b"__R15_UNTRUSTED_0__"))
        with self.assertRaises(ValueError):
            d.classify(raw.replace(b"__R15_ROOT_ROW_2,", b"__R15_ROOT_ROW_1,"))
        with self.assertRaises(ValueError):
            d.classify(raw.replace(b"__R15_ROOT_ROW_2,", b"__R15_ROOT_ROW_arbitrary,"))

    def test_root_count_bound(self):
        result = self.inspect((self.system, *("relative-synthetic" for _ in range(35))))
        self.assertEqual(len(result["roots"]), 32)
        self.assertTrue(result["rootCountLimit"])
        self.assertTrue(result["d14Predicate"]["inaccessibleRoot"])

    def test_real_effective_extra_root_prevents_ready(self):
        _, project, directory, parent = self.lane.fixture("effective-negative")
        extra = self.folder / "unexpected-empty-root"
        extra.mkdir()
        cache = directory / "analysis-cache"
        environment = self.lane.controlled_env(parent, self.lane.empty, cache)
        environment["PSModulePath"] += ";" + str(extra)
        command = d.startup(self.lane.native, self.lane.empty, cache, project, operation=mark("ENTRY"))
        argv = [str(self.lane.native.shell.path), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command]
        code, _, raw, problem = d.capture(argv, root=project, env=environment, ceiling=10, limit=65536, progress=lambda _: None)
        self.assertEqual((code, problem, console_marks(raw, d.FIELDS)), (97, None, {"BOUNDARY": 0}))

    def test_unexpected_and_tampered_module_members_are_denied(self):
        modules = d.stage_modules(self.lane.native, self.folder / "verification-control")
        extra = modules.path / "additional.dll"
        extra.write_bytes(b"synthetic unsigned content")
        self.assertFalse(modules.valid())
        with self.assertRaises(ValueError):
            component(extra, self.lane.native.catalog)
        extra.unlink()
        self.assertTrue(modules.valid())
        script = modules.files["Microsoft.PowerShell.Utility"]["Microsoft.PowerShell.Utility.psm1"].path
        self.assertEqual(canonical(script), script)
        with script.open("ab") as stream:
            stream.write(b"\n# synthetic change\n")
        self.assertFalse(modules.valid())


if __name__ == "__main__":
    unittest.main()
