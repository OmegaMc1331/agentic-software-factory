"""Verify the independently recorded R20 frontend bytes in the owned checkout."""

from hashlib import sha256
import json
import ntpath
import os
from pathlib import Path
import re
import stat

from ci_privacy import PrivacyError, bounded_read, is_link
from p14_d20 import CANDIDATE, CANDIDATE_NPM_LOCK_SHA256, Rejected, require

OUTPUT = Path("apps/dashboard/dist")
REFERENCE = Path(__file__).with_name("p14_d20_r20_assets.json")
REFERENCE_SHA256 = "ce4d1541b024306725d8a55d0364bf63085e3674ec6cdf14cf57ed54ff353c65"
ASSET_COUNT = 68
MAX_ASSET_BYTES = 8 << 20
ASSET_PATH = re.compile(r"(?:[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,79}/){0,3}[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,79}")
HASH = re.compile(r"[0-9a-f]{64}")


def unique_fields(pairs):
    fields = dict(pairs)
    require(len(fields) == len(pairs), "ASSET_REFERENCE_REJECTED")
    return fields


def reference_assets(raw, source):
    try:
        manifest = json.loads(raw, object_pairs_hook=unique_fields)
    except (UnicodeError, json.JSONDecodeError):
        raise Rejected("ASSET_REFERENCE_REJECTED") from None
    require(type(manifest) is dict and set(manifest) == {
        "schemaVersion", "sourceCommit", "npmLockSha256", "provenance", "assets"},
        "ASSET_REFERENCE_REJECTED")
    require(type(manifest["schemaVersion"]) is int and manifest["schemaVersion"] == 1 and
            manifest["sourceCommit"] == source == CANDIDATE and
            manifest["npmLockSha256"] == CANDIDATE_NPM_LOCK_SHA256 and
            manifest["provenance"] == "R20_LOCKED_FRONTEND_BUILD_MATCHED_Q9_LINUX", "ASSET_REFERENCE_SOURCE_REJECTED")
    records = manifest["assets"]
    require(type(records) is list and len(records) == ASSET_COUNT, "ASSET_REFERENCE_REJECTED")
    names = []
    for row in records:
        require(type(row) is dict and set(row) == {"path", "bytes", "sha256"} and
                type(row["path"]) is str and ASSET_PATH.fullmatch(row["path"]) and
                all(not ntpath.isreserved(part) for part in row["path"].split("/")) and
                type(row["bytes"]) is int and 0 < row["bytes"] <= MAX_ASSET_BYTES and
                type(row["sha256"]) is str and HASH.fullmatch(row["sha256"]), "ASSET_REFERENCE_REJECTED")
        names.append(row["path"])
    require(names == sorted(names) and len({name.casefold() for name in names}) == ASSET_COUNT,
            "ASSET_REFERENCE_REJECTED")
    return records


def verify_assets(source, output, commit):
    require(output == source / OUTPUT and source.resolve(strict=True) == source, "ASSET_OUTPUT_ASSOCIATION_REJECTED")
    try:
        raw = bounded_read(REFERENCE, 64 << 10).replace(b"\r\n", b"\n")
    except (OSError, PrivacyError):
        raise Rejected("ASSET_REFERENCE_REJECTED") from None
    reference_id = sha256(raw).hexdigest()
    require(reference_id == REFERENCE_SHA256, "ASSET_REFERENCE_IDENTITY_REJECTED")
    records = reference_assets(raw, commit)
    approved = {row["path"] for row in records}
    observed = {}
    unexpected = visited = 0
    try:
        for folder in (source, output.parent.parent, output.parent, output):
            info = folder.lstat()
            require(stat.S_ISDIR(info.st_mode) and not is_link(info), "ASSET_OUTPUT_UNSAFE")
        pending = [output]
        while pending:
            with os.scandir(pending.pop()) as children:
                for child in children:
                    visited += 1
                    require(visited <= 256, "ASSET_OUTPUT_LIMIT")
                    path = Path(child.path)
                    info = path.lstat()
                    require(not is_link(info), "ASSET_OUTPUT_UNSAFE")
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(path)
                        continue
                    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "ASSET_OUTPUT_UNSAFE")
                    name = path.relative_to(output).as_posix()
                    if name in approved:
                        body = bounded_read(path, MAX_ASSET_BYTES)
                        observed[name] = {"path": name, "bytes": len(body), "sha256": sha256(body).hexdigest()}
                    else:
                        unexpected += 1
    except FileNotFoundError:
        raise Rejected("ASSET_OUTPUT_MISSING") from None
    except (OSError, PrivacyError):
        raise Rejected("ASSET_OUTPUT_UNSAFE") from None
    comparisons = []
    digest_mismatches = size_mismatches = 0
    for expected in records:
        actual = observed.get(expected["path"])
        if actual is None:
            comparisons.append("MISSING")
            continue
        wrong_size = actual["bytes"] != expected["bytes"]
        wrong_digest = actual["sha256"] != expected["sha256"]
        size_mismatches += wrong_size
        digest_mismatches += wrong_digest
        comparisons.append("SIZE_AND_DIGEST" if wrong_size and wrong_digest else "SIZE" if wrong_size else
                           "DIGEST" if wrong_digest else "MATCH")
    observed_bytes = json.dumps([observed[name] for name in sorted(observed)], separators=(",", ":"), sort_keys=True)
    matched = comparisons.count("MATCH")
    passed = matched == ASSET_COUNT and unexpected == 0
    evidence = {
        "referenceManifestSha256": reference_id,
        "observedManifestSha256": sha256(observed_bytes.encode("ascii")).hexdigest(),
        "observedManifestComplete": unexpected == 0,
        "expectedCount": ASSET_COUNT, "observedCount": len(observed) + unexpected, "matchedCount": matched,
        "missingCount": comparisons.count("MISSING"), "unexpectedCount": unexpected,
        "digestMismatchCount": digest_mismatches, "sizeMismatchCount": size_mismatches,
        "verdict": "PASS" if passed else "FAIL", "comparisons": comparisons,
        "sourceCommit": commit, "buildOutput": "CANDIDATE_DASHBOARD_DIST",
    }
    if not passed:
        code = ("ASSET_INVENTORY_MISMATCH" if evidence["missingCount"] or unexpected else "ASSET_CONTENT_MISMATCH")
        raise Rejected(code, evidence)
    return evidence
