"""Fixed D14 operations and scheduling. No operation depends on another case's fixture."""

from dataclasses import dataclass, replace

SENTINEL = "ASF_R11_POWERSHELL_SYNTHETIC_TOKEN"
MANAGEMENT = "Microsoft.PowerShell.Management"
UTILITY = "Microsoft.PowerShell.Utility"
MODULES = {MANAGEMENT: "eefcb906-b326-4e99-9f54-8b4bb6ef3c6d", UTILITY: "1da87e53-152b-403e-98dc-74d7b4d63d59"}
MODULE_FOR = {"Test-Path": MANAGEMENT, "Set-Content": MANAGEMENT, "Get-Content": MANAGEMENT, "Select-Object": UTILITY}
PROOF = b"__ASF_P06_NATIVE__\r\n"
FIELDS = {
    "ENTRY": 1, "BEFORE": 1, "RETURN": 1, "VALUE": 2, "ERROR": 5, "END": 1, "INJECTED": 1,
    "IMPORT_BEGIN": 1, "IMPORT_RETURN": 1, "IMPORT_ID": 1, "IMPORT_ERROR": 5,
    "INVENTORY_BEGIN": 1, "BEFORE_LOADED": 1, "AFTER_BEGIN": 1, "AFTER_LOADED": 1,
    "INVENTORY_ERROR": 5, "SEARCH_OVERRIDE": 1, "AUTO": 4,
}
ENV_FIELDS = {
    "MAJOR": 99, "MINOR": 99, "BUILD": 99999, "REVISION": 99999, "DESKTOP": 1,
    "BITS": 64, "CONSOLE": 1, "INPUT_REDIRECTED": 1, "OUTPUT_REDIRECTED": 1,
    "MODULEPATH": 1, "ROOTS": 32, "SYSTEM": 1, "PROFILE_ROOT": 1, "OTHER_VERSION": 1,
    "NETWORK": 1, "INACCESSIBLE": 1, "UNTRUSTED": 1, "SHADOW": 1, "PROFILE": 1,
    "LOCALAPPDATA": 1, "CACHE_CATEGORY": 2, "CACHE_WRITABLE": 1, "AUTHORIZED_ROOT": 1,
    "DISCOVERY_SAFE": 1,
}
ERRORS = {
    1: "COMMAND_NOT_FOUND", 2: "ACCESS_DENIED", 3: "MISSING_PATH", 4: "MODULE_OR_ASSEMBLY_LOAD",
    5: "OTHER_POWERSHELL_ERROR",
}
AUTO = {0: "UNSET_ENGINE_DEFAULT", 1: "ALL", 2: "MODULE_QUALIFIED", 3: "NONE", 4: "OTHER"}


@dataclass(frozen=True)
class Probe:
    name: str
    operation: str
    command: str | None = None
    mode: str = "interactive"
    variant: str = "baseline"
    positive: bool = False
    file_proof: str | None = None

    @property
    def credential(self):
        return self.operation in {"dotnet-env", "env"}

    @property
    def expected(self):
        return int(self.positive) if self.credential else 1


BASE = (
    Probe("environment", "environment", mode="ordinary"),
    Probe("asf-expression", "expression"),
    Probe("dotnet-filtered", "dotnet-env"),
    Probe("dotnet-positive", "dotnet-env", positive=True),
    Probe("provider-filtered", "env", "Test-Path"),
    Probe("provider-positive", "env", "Test-Path", positive=True),
    Probe("core-get-module", "core", "Get-Module"),
    Probe("utility-select", "select", "Select-Object"),
    Probe("lookup-test-path", "lookup", "Test-Path"),
    Probe("lookup-set-content", "lookup", "Set-Content"),
    Probe("lookup-get-content", "lookup", "Get-Content"),
    Probe("lookup-select-object", "lookup", "Select-Object"),
    Probe("qualified-management", "path", "Test-Path", variant="qualified"),
    Probe("qualified-utility", "select", "Select-Object", variant="qualified"),
    Probe("trusted-management", "path", "Test-Path", variant="trusted"),
    Probe("trusted-utility", "select", "Select-Object", variant="trusted"),
    Probe("dotnet-file-write", "dotnet-write", file_proof="write"),
    Probe("cmdlet-file-write", "write", "Set-Content", file_proof="write"),
    Probe("dotnet-file-read", "dotnet-read", file_proof="read"),
    Probe("cmdlet-file-read", "read", "Get-Content", file_proof="read"),
    Probe("startup-provider", "env", "Test-Path", mode="startup"),
    Probe("ordinary-provider", "env", "Test-Path", mode="ordinary"),
)
BY_NAME = {probe.name: probe for probe in BASE}
OPTIONAL = ("auto-management", "auto-utility", "trusted-file-write", "trusted-file-read",
            "system-search", "ordinary-counterpart", "cache-override")
DISCRIMINATORS = ("lookup-test-path", "lookup-select-object", "lookup-set-content", "lookup-get-content",
                  "provider-filtered", "utility-select", "cmdlet-file-write", "cmdlet-file-read")
SHELL_RESULTS = {"ENTERED_NO_RETURN", "RETURNED_TYPED_ERROR", "SEMANTIC_MISMATCH"}


def optional_probes(rows):
    """Select the fixed comparison and only change its prescribed discovery input."""
    result = {}
    for family, lookup in (("management", "lookup-test-path"), ("utility", "lookup-select-object")):
        if rows["core-get-module"]["state"] == "PASS" and (
            rows[lookup]["state"] == "PASS" or rows[lookup]["classification"] in SHELL_RESULTS
        ):
            probe = BY_NAME[lookup]
            name = f"auto-{family}"
            result[name] = replace(probe, name=name, variant="inventory")
    for mode in ("write", "read"):
        base = f"cmdlet-file-{mode}"
        if (rows[base]["classification"] in SHELL_RESULTS and
                rows["trusted-management"]["evidence"].get("importIdentity") is True):
            name = f"trusted-file-{mode}"
            result[name] = replace(BY_NAME[base], name=name, variant="trusted")
    trigger = next((name for name in DISCRIMINATORS if rows[name]["classification"] in SHELL_RESULTS), None)
    if trigger is not None:
        probe = BY_NAME[trigger]
        result["system-search"] = replace(probe, name="system-search", variant="system-search")
        if trigger != "provider-filtered":
            result["ordinary-counterpart"] = replace(probe, name="ordinary-counterpart", mode="ordinary")
    ordinary = "ordinary-counterpart" if "ordinary-counterpart" in result else "ordinary-provider"
    if (ordinary in rows and rows[ordinary]["classification"] in SHELL_RESULTS and
            rows["environment"]["evidence"].get("cacheWritable") is True):
        base = result.get(ordinary) or BY_NAME[ordinary]
        result["cache-override"] = replace(base, name="cache-override", variant="cache-override")
    return result


def quote(text):
    return "'" + str(text).replace("'", "''") + "'"


def mark(field, expr="1"):
    # The complete marker can only come from shell evaluation.
    return f"[Console]::WriteLine(('_'+'_R14_{field}_'+({expr})+'__'))"


def typed_error(field):
    return (
        "$r14Error=5;"
        "if($_.Exception -is [Management.Automation.CommandNotFoundException]){$r14Error=1}"
        "elseif($_.Exception -is [UnauthorizedAccessException]){$r14Error=2}"
        "elseif($_.Exception -is [IO.FileNotFoundException] -or "
        "$_.Exception -is [Management.Automation.ItemNotFoundException]){$r14Error=3}"
        "elseif($_.Exception -is [IO.FileLoadException] -or "
        "$_.Exception -is [BadImageFormatException]){$r14Error=4};"
        + mark(field, "$r14Error")
    )


def script(probe, installation):
    """Build a bounded inline command using fixed operations and verified system locations."""
    if probe.operation == "expression":
        return ";".join([mark("ENTRY"), mark("BEFORE"), "$r14=6*7", mark("RETURN"),
                         mark("VALUE", "[int]($r14 -ceq 42)"), mark("END")])
    mod = MODULE_FOR.get(probe.command)
    symbol = f"{mod}\\{probe.command}" if probe.variant == "qualified" else probe.command
    expr = "__ASF_P06_NATIVE__"
    # Use the actual authorized PowerShell location. ConsoleHost's process directory
    # is independently checked by the startup environment case.
    obs_path = "[IO.Path]::Combine($PWD.ProviderPath,'r14-proof.txt')"
    target = "'r14-proof.txt'"
    file_good = f"('{expr}'+[char]13+[char]10)"
    operation = {
        "dotnet-env": f"$r14=($null -ne [Environment]::GetEnvironmentVariable('{SENTINEL}'))",
        "env": f"$r14={symbol} -LiteralPath 'Env:{SENTINEL}' -ErrorAction Stop",
        "core": f"$r14=@(Get-Module -Name '{MANAGEMENT}' -ErrorAction Stop).Count",
        "select": f"$r14={symbol} -InputObject ([pscustomobject]@{{N=42}}) -ExpandProperty N -ErrorAction Stop",
        "lookup": f"$r14=Get-Command -Name '{probe.command}' -CommandType Cmdlet -ErrorAction Stop",
        "path": f"$r14={symbol} -LiteralPath '.' -PathType Container -ErrorAction Stop",
        "dotnet-write": f"[IO.File]::WriteAllText({obs_path},{file_good},[Text.Encoding]::ASCII);$r14=$true",
        "write": f"{symbol} -LiteralPath {target} -Value '{expr}' -Encoding ASCII -ErrorAction Stop;$r14=$true",
        "dotnet-read": f"$r14=([IO.File]::ReadAllText({obs_path}) -ceq {file_good})",
        "read": f"$r14=(({symbol} -LiteralPath {target} -Raw -ErrorAction Stop) -ceq {file_good})",
    }[probe.operation]
    value = {
        "select": "[int]($r14 -ceq 42)", "core": "[int]($r14 -in (0,1))",
        "lookup": f"$(if($r14.Name -ceq '{probe.command}' -and $r14.ModuleName -ceq '{mod}'){{1}}else{{2}})",
    }.get(probe.operation, "[int][bool]$r14")
    parts = [mark("ENTRY"), ";try{", "$ErrorActionPreference='Stop';"]
    if probe.positive:
        observed = f"[int]($null -ne [Environment]::GetEnvironmentVariable('{SENTINEL}'))"
        parts.extend([f"[Environment]::SetEnvironmentVariable('{SENTINEL}',[string][char]88);",
                      mark("INJECTED", observed), ";"])
    if probe.command:
        # Inspect the preference without using a cmdlet that could trigger discovery.
        parts.extend(["$r14Auto=switch([string]$PSModuleAutoLoadingPreference){''{0}'All'{1}"
                      "'ModuleQualified'{2}'None'{3}default{4}};", mark("AUTO", "$r14Auto"), ";"])
    if probe.variant in {"trusted", "system-search"}:
        system = quote(installation["root"])
        parts.append(f"$r14System={system};if(-not [string]::Equals([IO.Path]::Combine($PSHOME,'Modules'),"
                     "$r14System,[StringComparison]::OrdinalIgnoreCase)){throw [InvalidOperationException]::new()};")
    if probe.variant == "system-search":
        parts.extend(["$env:PSModulePath=$r14System;", mark("SEARCH_OVERRIDE"), ";"])
    if probe.variant == "trusted":
        manifest = quote(installation["manifests"][mod])
        parts.extend([
            mark("IMPORT_BEGIN"), ";try{",
            f"$r14Module=Import-Module -Name {manifest} -PassThru -ErrorAction Stop;",
            mark("IMPORT_RETURN"), ";",
            f"$r14Id=($r14Module.Name -ceq '{mod}' -and $r14Module.Guid -eq [guid]'{MODULES[mod]}' "
            f"-and [string]::Equals($r14Module.Path,{manifest},[StringComparison]::OrdinalIgnoreCase));",
            mark("IMPORT_ID", "[int]$r14Id"), ";if(-not $r14Id){throw [InvalidOperationException]::new()};",
            f"}}catch{{{typed_error('IMPORT_ERROR')};throw}};",
        ])
    if probe.variant == "inventory":
        parts.extend([mark("INVENTORY_BEGIN"), f";try{{$r14Loaded=@(Get-Module -Name '{mod}' -ErrorAction Stop).Count;",
                      mark("BEFORE_LOADED", "[int]($r14Loaded -gt 0)"), f";}}catch{{{typed_error('INVENTORY_ERROR')};throw}};"])
    parts.extend([mark("BEFORE"), ";", operation, ";", mark("RETURN"), ";", mark("VALUE", value), ";"])
    if probe.variant == "inventory":
        parts.extend([mark("AFTER_BEGIN"), f";try{{$r14Loaded=@(Get-Module -Name '{mod}' -ErrorAction Stop).Count;",
                      mark("AFTER_LOADED", "[int]($r14Loaded -gt 0)"), f";}}catch{{{typed_error('INVENTORY_ERROR')};throw}};"])
    parts.extend(["}catch{", typed_error("ERROR"), "};", mark("END")])
    command = "".join(parts)
    if len(command) > 3800 or "\n" in command or "__R14_" in command:
        raise ValueError("D14 input envelope is invalid")
    return command
