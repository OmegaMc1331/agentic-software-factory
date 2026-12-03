"""Admit fixed per-root discovery evidence and reconcile the D14 predicate."""

import re

from p14_d15_results import console_marks, need
from p14_d15_cases import AUTO

ROOT_FIELDS = ("ordinal", "category", "absolute", "existence", "object", "locality", "canonical", "rootReparse",
               "ancestorReparse", "system", "machine", "profile", "other", "entries", "scanned", "shadow", "childReparse", "mask")
ROOT_CAPS = (32, 8, 1, 2, 3, 2, 2, 1, 1, 1, 1, 1, 1, 256, 2, 1, 1, 2047)
CATEGORIES = ("", "VERIFIED_SYSTEM_MODULE_ROOT", "EXPECTED_MACHINE_MODULE_ROOT", "PROFILE_MODULE_ROOT",
              "OTHER_POWERSHELL_VERSION_ROOT", "OTHER_LOCAL_ROOT", "NETWORK_ROOT", "INVALID_PATH", "UNKNOWN_ROOT")
REASONS = ("NON_ABSOLUTE_PATH", "NETWORK_LOCATION", "ROOT_REPARSE_POINT", "ANCESTOR_REPARSE_POINT", "NON_DIRECTORY",
           "NON_MACHINE_ROOT_POPULATED", "CHILD_REPARSE_POINT", "TARGET_MODULE_SHADOW", "ACCESS_FAILURE",
           "ENUMERATION_LIMIT", "CANONICALIZATION_FAILURE")
INACCESSIBLE = frozenset(REASONS[8:])
UNTRUSTED = frozenset(REASONS[index] for index in (0, 2, 3, 4, 5, 6))
HEADER = {"ENTRY": 1, "BEFORE": 1, "MAJOR": 99, "MINOR": 99, "BUILD": 99999, "REVISION": 99999,
          "DESKTOP": 1, "BITS": 64, "CONSOLE": 1, "INPUT_REDIRECTED": 1, "OUTPUT_REDIRECTED": 1, "AUTO": 4,
          "AUTHORIZED_ROOT": 1, "LOCALAPPDATA": 1, "CACHE_DEFAULT": 1, "CACHE_WRITABLE": 1, "MODULEPATH": 1, "ROOTS": 32,
          "ROOT_LIMIT": 1, "SYSTEM": 1, "PROFILE_ROOT": 1, "OTHER_VERSION": 1, "NETWORK": 1, "INACCESSIBLE": 1,
          "UNTRUSTED": 1, "SHADOW": 1, "DISCOVERY_SAFE": 1, "RETURN": 1, "VALUE": 1, "END": 1}
ROOT_PREFIX = b"__R15_ROOT_ROW_"
ROOT_LINE = re.compile(rb"__R15_ROOT_ROW_([0-9]{1,4}(?:,[0-9]{1,4}){17})__")


def root(numbers, ordinal):
    need(len(numbers) == len(ROOT_FIELDS) and all(0 <= number <= cap for number, cap in zip(numbers, ROOT_CAPS, strict=True)))
    row = dict(zip(ROOT_FIELDS, numbers, strict=True))
    category = row["category"]
    need(row["ordinal"] == ordinal and category != 0 and not (row["system"] and row["machine"]))
    need(category == (6 if row["locality"] == 2 else 7 if not row["absolute"] or row["canonical"] == 2 else
                      1 if row["system"] else 2 if row["machine"] else 3 if row["profile"] else
                      4 if row["other"] else 5 if row["locality"] == 1 else 8))
    need((row["existence"] == 1) == (row["object"] != 0) and
         (row["object"] == 3) == bool(row["rootReparse"]) and
         (not row["ancestorReparse"] or row["existence"] == row["object"] == row["rootReparse"] == 0) and
         (row["locality"] != 1 or row["absolute"] == row["canonical"] == 1) and
         (row["absolute"] != 0 or row["locality"] == row["canonical"] == 0) and
         (not any(row[key] for key in ("system", "machine", "profile", "other", "existence", "object", "ancestorReparse"))
          or row["locality"] == 1))
    needs_inventory = row["object"] == 1 and not row["system"]
    need(bool(row["scanned"]) == needs_inventory and
         (not row["entries"] or needs_inventory) and (not (row["shadow"] or row["childReparse"]) or row["entries"] > 0))
    access, limit = bool(row["mask"] & 256), bool(row["mask"] & 512)
    need(not limit or (row["scanned"] == 2 and row["entries"] == 256))
    need(not access or ((row["locality"] in {0, 1} and row["canonical"] == 1 and row["object"] == 0 and row["existence"] == 0)
                        or row["scanned"] == 2))
    need(not (access and limit) and (row["scanned"] != 2 or access or limit))
    reasons = (not row["absolute"], row["locality"] == 2, row["rootReparse"], row["ancestorReparse"],
               row["object"] == 2, needs_inventory and not row["machine"] and row["entries"] > 0, row["childReparse"],
               row["shadow"], access, limit, row["canonical"] == 2)
    need(sum(1 << index for index, observed in enumerate(reasons) if observed) == row["mask"])
    return {
        "ordinal": ordinal, "category": CATEGORIES[category], "absolute": bool(row["absolute"]),
        "existence": ("UNOBSERVED", "PRESENT", "MISSING")[row["existence"]],
        "filesystemObject": ("UNOBSERVED", "DIRECTORY", "NON_DIRECTORY", "REPARSE")[row["object"]],
        "locality": ("UNOBSERVED", "LOCAL", "NETWORK")[row["locality"]],
        "canonicalization": ("NOT_RUN", "LEXICALLY_NORMALIZED", "FAILED")[row["canonical"]],
        "rootReparse": bool(row["rootReparse"]), "ancestorReparse": bool(row["ancestorReparse"]),
        "systemMatch": bool(row["system"]), "machineMatch": bool(row["machine"]), "profileRelative": bool(row["profile"]),
        "otherVersion": bool(row["other"]), "entryCount": row["entries"],
        "enumeration": ("NOT_RUN", "COMPLETE", "PARTIAL")[row["scanned"]],
        "targetShadow": bool(row["shadow"]), "childReparse": bool(row["childReparse"]),
        "reasons": [reason for reason, observed in zip(REASONS, reasons, strict=True) if observed],
    }


def classify(raw):
    need(len(raw) <= 64 * 1024)
    roots = []
    remaining = []
    for line in raw.splitlines():
        if line.startswith(ROOT_PREFIX):
            match = ROOT_LINE.fullmatch(line)
            need(match is not None and len(roots) < 32)
            roots.append(root(tuple(map(int, match[1].split(b","))), len(roots) + 1))
        else:
            remaining.append(line)
    marks = console_marks(b"\n".join(remaining), HEADER)
    need(marks.keys() == HEADER.keys() and set(marks[k] for k in ("ENTRY", "BEFORE", "RETURN", "END", "DESKTOP",
         "CONSOLE", "INPUT_REDIRECTED", "OUTPUT_REDIRECTED")) == {1} and
         (marks["MAJOR"], marks["MINOR"], marks["BITS"]) == (5, 1, 64) and marks["ROOTS"] == len(roots) and
         (marks["MODULEPATH"] or not roots) and (not marks["ROOT_LIMIT"] or len(roots) == 32))
    all_reasons = {reason for item in roots for reason in item["reasons"]}
    eligible = [item for item in roots if not item["rootReparse"] and not item["ancestorReparse"]]
    derived = {
        "SYSTEM": any(item["systemMatch"] and item["filesystemObject"] == "DIRECTORY" for item in roots),
        "PROFILE_ROOT": any(item["profileRelative"] for item in eligible),
        "OTHER_VERSION": any(item["otherVersion"] for item in eligible),
        "NETWORK": "NETWORK_LOCATION" in all_reasons,
        "INACCESSIBLE": bool(all_reasons & INACCESSIBLE) or bool(marks["ROOT_LIMIT"]),
        "UNTRUSTED": bool(all_reasons & UNTRUSTED), "SHADOW": "TARGET_MODULE_SHADOW" in all_reasons,
    }
    safe = (derived["SYSTEM"] and all(marks[key] for key in ("AUTHORIZED_ROOT", "LOCALAPPDATA", "CACHE_WRITABLE"))
            and not any(derived[key] for key in ("NETWORK", "INACCESSIBLE", "UNTRUSTED", "SHADOW")))
    need(all(marks[key] == observed for key, observed in derived.items()) and marks["DISCOVERY_SAFE"] == marks["VALUE"] == int(safe))
    return {
        "roots": roots, "rootCountLimit": bool(marks["ROOT_LIMIT"]),
        "powerShellVersion": f"5.1.{marks['BUILD']}.{marks['REVISION']}", "bitness": 64, "host": "CONSOLE_REDIRECTED",
        "originalAutoload": AUTO[marks["AUTO"]], "disposableLocalAppData": bool(marks["LOCALAPPDATA"]),
        "cacheWritable": bool(marks["CACHE_WRITABLE"]), "defaultCache": bool(marks["CACHE_DEFAULT"]),
        "authorizedRoot": bool(marks["AUTHORIZED_ROOT"]), "modulePathPresent": bool(marks["MODULEPATH"]),
        "d14Predicate": {"discoverySafe": safe, "untrustedRoot": derived["UNTRUSTED"], "targetShadow": derived["SHADOW"],
                         "networkRoot": derived["NETWORK"], "inaccessibleRoot": derived["INACCESSIBLE"],
                         "systemModuleRoot": derived["SYSTEM"], "profileModuleRoot": derived["PROFILE_ROOT"],
                         "otherVersionRoot": derived["OTHER_VERSION"]},
    }


def eligible_original(audit):
    # The unmodified original has no pre-import handshake. Require a stronger
    # discovery inventory for that launch than the historical D14 boolean.
    return (audit["d14Predicate"]["discoverySafe"] and audit["defaultCache"] and
            sum(item["systemMatch"] for item in audit["roots"]) == 1 and
            all(item["systemMatch"] or (item["entryCount"] == 0 and not item["reasons"] and
                (item["existence"] == "MISSING" or item["enumeration"] == "COMPLETE")) for item in audit["roots"]))
