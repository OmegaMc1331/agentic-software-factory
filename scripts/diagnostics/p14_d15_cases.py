"""Fixed PowerShell operations for the controlled no-module and system-module lanes."""

from dataclasses import dataclass

SENTINEL = "ASF_R11_POWERSHELL_SYNTHETIC_TOKEN"
MANAGEMENT = "Microsoft.PowerShell.Management"
UTILITY = "Microsoft.PowerShell.Utility"
MODULE_FOR = {"Test-Path": MANAGEMENT, "Set-Content": MANAGEMENT, "Get-Content": MANAGEMENT, "Select-Object": UTILITY}
PROOF = b"__ASF_P06_NATIVE__\r\n"
FIELDS = {
    "READY": 1, "BOUNDARY": 1, "LAUNCH": 2, "EFFECTIVE": 1, "MODULE_ID": 2,
    "ENTRY": 1, "BEFORE": 1, "RETURN": 1, "VALUE": 2, "ERROR": 5, "END": 1, "INJECTED": 1,
    "IMPORT_BEGIN": 1, "IMPORT_RETURN": 1, "IMPORT_ID": 1, "IMPORT_ERROR": 5,
    "INVENTORY_BEGIN": 1, "BEFORE_LOADED": 1, "AFTER_BEGIN": 1, "AFTER_LOADED": 1,
    "INVENTORY_ERROR": 5, "AUTO": 4,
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

    @property
    def scope(self):
        return "system-modules" if self.command else "no-modules"


PROBES = (
    Probe("asf-expression", "expression"),
    Probe("dotnet-filtered", "dotnet-env"),
    Probe("dotnet-positive", "dotnet-env", positive=True),
    Probe("dotnet-file-write", "dotnet-write", file_proof="write"),
    Probe("dotnet-file-read", "dotnet-read", file_proof="read"),
    Probe("provider-filtered", "env", "Test-Path"),
    Probe("provider-positive", "env", "Test-Path", positive=True),
    Probe("lookup-test-path", "lookup", "Test-Path", variant="inventory"),
    Probe("lookup-set-content", "lookup", "Set-Content", variant="inventory"),
    Probe("lookup-get-content", "lookup", "Get-Content", variant="inventory"),
    Probe("lookup-select-object", "lookup", "Select-Object", variant="inventory"),
    Probe("qualified-management", "path", "Test-Path", variant="qualified"),
    Probe("qualified-utility", "select", "Select-Object", variant="qualified"),
    Probe("trusted-management", "path", "Test-Path", variant="trusted"),
    Probe("trusted-utility", "select", "Select-Object", variant="trusted"),
    Probe("cmdlet-file-write", "write", "Set-Content", file_proof="write"),
    Probe("cmdlet-file-read", "read", "Get-Content", file_proof="read"),
    Probe("startup-provider", "env", "Test-Path", mode="startup"),
    Probe("ordinary-provider", "env", "Test-Path", mode="ordinary"),
    Probe("controlled-acceptance", "acceptance", "Test-Path", file_proof="original"),
)
BY_NAME = {probe.name: probe for probe in PROBES}
CREDENTIALS = ("dotnet-filtered", "dotnet-positive", "provider-filtered", "provider-positive")
LEAKS = {"FILTERED_SENTINEL_PRESENT", "PRODUCTION_FILTER_LEAK"}
ORIGINAL_INPUT = (
    "if (-not (Test-Path Env:ASF_R11_POWERSHELL_SYNTHETIC_TOKEN)) { ",
    "Set-Content -LiteralPath terminal-proof.txt -Value '__ASF_P06_NATIVE__' -ErrorAction Stop; ",
    "Get-Content -LiteralPath terminal-proof.txt -ErrorAction Stop; ",
    "[Console]::WriteLine('__ASF_P06_' + 'PS_DONE__') }\r\n",
)


def quote(text):
    return "'" + str(text).replace("'", "''") + "'"


def mark(field, expr="1"):
    return f"[Console]::WriteLine(('_'+'_R15_{field}_'+({expr})+'__'))"


def startup(native, search, cache, project, operation=None, *, autoload=False):
    """Check the effective path in the actual child before enabling discovery."""
    expected = {
        "PSModulePath": search, "PSModuleAnalysisCachePath": cache,
        "LOCALAPPDATA": cache.parent, "TMP": search.parent, "TEMP": search.parent,
    }
    checks = [
        f"[string]::Equals([Environment]::GetEnvironmentVariable('{key}'),{quote(value)},[StringComparison]::OrdinalIgnoreCase)"
        for key, value in expected.items()
    ]
    checks += [
        f"[string]::Equals($PSHOME,{quote(native.home)},[StringComparison]::OrdinalIgnoreCase)",
        f"($PWD.Provider.Name -eq 'FileSystem' -and [string]::Equals($PWD.ProviderPath,{quote(project)},[StringComparison]::OrdinalIgnoreCase))",
    ]
    for name, assembly in native.engine.items():
        checks.append(f"$r15Engine.ContainsKey('{name}') -and [string]::Equals($r15Engine['{name}'],"
                      f"{quote(assembly.path)},[StringComparison]::OrdinalIgnoreCase)")
    # Initial search paths are set before the verified console executable starts.
    # No profiles run. The only discovery before the boundary is the intrinsic
    # Core loaded-module inventory, with autoload disabled.
    head = (
        "$global:PSModuleAutoLoadingPreference='None';"
        "$global:asfR15Search=$env:PSModulePath;"
        "$r15Engine=@{};foreach($r15Assembly in [AppDomain]::CurrentDomain.GetAssemblies()){"
        "if(-not $r15Assembly.IsDynamic){$r15Engine[$r15Assembly.GetName().Name]=$r15Assembly.Location}};"
        f"if(-not ({' -and '.join(checks)}) -or "
        "@(Microsoft.PowerShell.Core\\Get-Module -All -ErrorAction Stop).Count -ne 0)"
        f"{{{mark('BOUNDARY', '0')};exit 97}};"
        + ("" if not autoload else "$global:PSModuleAutoLoadingPreference='All';")
        + f"{mark('BOUNDARY')};{mark('READY')}"
    )
    return head + (";" + operation if operation else "")


def typed_error(field):
    return (
        "$r15Error=5;"
        "if($_.Exception -is [Management.Automation.CommandNotFoundException]){$r15Error=1}"
        "elseif($_.Exception -is [UnauthorizedAccessException]){$r15Error=2}"
        "elseif($_.Exception -is [IO.FileNotFoundException] -or "
        "$_.Exception -is [Management.Automation.ItemNotFoundException]){$r15Error=3}"
        "elseif($_.Exception -is [IO.FileLoadException] -or "
        "$_.Exception -is [BadImageFormatException]){$r15Error=4};"
        + mark(field, "$r15Error")
    )


def module_check(probe, modules):
    from r15_trust import MANIFESTS

    name, command = MODULE_FOR[probe.command], probe.command
    guid = MANIFESTS[name][0]
    assembly = modules.assemblies[name]
    staged = modules.files[name]
    manifest = modules.sources[name][0] if probe.variant == "trusted" else staged[name + ".psd1"]
    copy = staged[assembly.path.name].path
    find = "$r15Cmd=$r15" if probe.operation == "lookup" else (
        f"$r15Cmd=Microsoft.PowerShell.Core\\Get-Command -Name '{command}' -CommandType Cmdlet -ListImported -ErrorAction Stop"
    )
    return (
        f"{find};$r15Module=$r15Cmd.Module;$r15Assembly=$r15Cmd.ImplementingType.Assembly;"
        "$r15Binding=0;"
        f"if($r15Cmd.Name -ceq '{command}' -and $r15Module.Name -ceq '{name}' "
        f"-and $r15Module.Guid -eq [guid]'{guid}' -and $r15Module.Version -eq [version]'3.1.0.0' "
        f"-and [string]::Equals($r15Module.Path,{quote(manifest.path)},[StringComparison]::OrdinalIgnoreCase))"
        "{"
        f"if([string]::Equals($r15Assembly.Location,{quote(assembly.path)},[StringComparison]::OrdinalIgnoreCase)){{$r15Binding=1}}"
        f"elseif([string]::Equals($r15Assembly.Location,{quote(copy)},[StringComparison]::OrdinalIgnoreCase)){{$r15Binding=2}}"
        "};"
        + mark("MODULE_ID", "$r15Binding") + ";"
    )


def script(probe, modules=None):
    preference = "All" if probe.command else "None"
    guard = (
        f"if($env:PSModulePath -cne $global:asfR15Search -or $PSModuleAutoLoadingPreference -ne '{preference}' "
        "-or @(Microsoft.PowerShell.Core\\Get-Module -All -ErrorAction Stop).Count -ne 0)"
        f"{{{mark('EFFECTIVE', '0')};exit 97}};{mark('EFFECTIVE')}"
    )
    if probe.operation == "expression":
        return ";".join([mark("ENTRY"), guard, mark("BEFORE"), "$r15=6*7", mark("RETURN"),
                         mark("VALUE", "[int]($r15 -ceq 42)"), mark("END")])
    module = MODULE_FOR.get(probe.command)
    symbol = f"{module}\\{probe.command}" if probe.variant == "qualified" else probe.command
    literal = "'__ASF_P06_NATIVE__'"
    path = "[IO.Path]::Combine($PWD.ProviderPath,'r15-proof.txt')"
    target = "'r15-proof.txt'"
    file_good = f"({literal}+[char]13+[char]10)"
    operation = {
        "dotnet-env": f"$r15=($null -ne [Environment]::GetEnvironmentVariable('{SENTINEL}'))",
        "env": f"$r15={symbol} -LiteralPath 'Env:{SENTINEL}' -ErrorAction Stop",
        "select": f"$r15={symbol} -InputObject ([pscustomobject]@{{N=42}}) -ExpandProperty N -ErrorAction Stop",
        "lookup": f"$r15=Get-Command -Name '{probe.command}' -CommandType Cmdlet -ErrorAction Stop",
        "path": f"$r15={symbol} -LiteralPath '.' -PathType Container -ErrorAction Stop",
        "dotnet-write": f"[IO.File]::WriteAllText({path},{file_good},[Text.Encoding]::ASCII);$r15=$true",
        "write": f"{symbol} -LiteralPath {target} -Value {literal} -Encoding ASCII -ErrorAction Stop;$r15=$true",
        "dotnet-read": f"$r15=([IO.File]::ReadAllText({path}) -ceq {file_good})",
        "read": f"$r15=(({symbol} -LiteralPath {target} -Raw -ErrorAction Stop) -ceq {file_good})",
        "acceptance": "".join(ORIGINAL_INPUT).rstrip("\r\n") + ";$r15=$true",
    }[probe.operation]
    value = {"select": "[int]($r15 -ceq 42)", "lookup": "[int]($r15Binding -gt 0)"}.get(probe.operation, "[int][bool]$r15")
    parts = [mark("ENTRY"), ";try{", "$ErrorActionPreference='Stop';"]
    parts.extend([guard, ";"])
    if probe.positive:
        observed = f"[int]($null -ne [Environment]::GetEnvironmentVariable('{SENTINEL}'))"
        parts.extend([f"[Environment]::SetEnvironmentVariable('{SENTINEL}',[string][char]88);",
                      mark("INJECTED", observed), ";"])
    if probe.command:
        parts.extend([mark("AUTO", "1"), ";"])
    if probe.variant == "trusted":
        from r15_trust import MANIFESTS

        manifest = quote(modules.sources[module][0].path)
        guid = MANIFESTS[module][0]
        parts.extend([
            mark("IMPORT_BEGIN"), ";try{",
            f"$r15Import=Import-Module -Name {manifest} -PassThru -ErrorAction Stop;",
            mark("IMPORT_RETURN"), ";",
            f"$r15Id=($r15Import.Name -ceq '{module}' -and $r15Import.Guid -eq [guid]'{guid}' "
            f"-and [string]::Equals($r15Import.Path,{manifest},[StringComparison]::OrdinalIgnoreCase));",
            mark("IMPORT_ID", "[int]$r15Id"), ";if(-not $r15Id){throw [InvalidOperationException]::new()};",
            f"}}catch{{{typed_error('IMPORT_ERROR')};throw}};",
        ])
    if probe.variant == "inventory":
        parts.extend([mark("INVENTORY_BEGIN"), f";try{{$r15Loaded=@(Get-Module -Name '{module}' -ErrorAction Stop).Count;",
                      mark("BEFORE_LOADED", "[int]($r15Loaded -gt 0)"), f";}}catch{{{typed_error('INVENTORY_ERROR')};throw}};"])
    parts.extend([mark("BEFORE"), ";", operation, ";", mark("RETURN"), ";"])
    if probe.credential:
        parts.extend([mark("VALUE", value), ";"])
    if probe.command:
        parts.append(module_check(probe, modules))
    if not probe.credential:
        parts.extend([mark("VALUE", value), ";"])
    if probe.variant == "inventory":
        parts.extend([mark("AFTER_BEGIN"), f";try{{$r15Loaded=@(Get-Module -Name '{module}' -ErrorAction Stop).Count;",
                      mark("AFTER_LOADED", "[int]($r15Loaded -gt 0)"), f";}}catch{{{typed_error('INVENTORY_ERROR')};throw}};"])
    parts.extend(["}catch{", typed_error("ERROR"), "};", mark("END")])
    command = "".join(parts)
    if len(command) > 4400 or "\n" in command or "__R15_" in command:
        raise ValueError("Invalid probe input envelope")
    return command
