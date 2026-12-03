"""Frozen cache arms and the small, shared PowerShell payload."""

from dataclasses import dataclass
from pathlib import Path

from r15_trust import MANAGEMENT, MANIFESTS

SENTINEL = "ASF_R11_POWERSHELL_SYNTHETIC_TOKEN"
ORIGINAL = "native_powershell_starts_with_filtered_os_environment"
ORIGINAL_INPUT = (
    "if (-not (Test-Path Env:ASF_R11_POWERSHELL_SYNTHETIC_TOKEN)) { ",
    "Set-Content -LiteralPath terminal-proof.txt -Value '__ASF_P06_NATIVE__' -ErrorAction Stop; ",
    "Get-Content -LiteralPath terminal-proof.txt -ErrorAction Stop; ",
    "[Console]::WriteLine('__ASF_P06_' + 'PS_DONE__') }\r\n",
)
PROOF = b"__ASF_P06_NATIVE__\r\n"
VARIANTS = {"A": 1, "B": 2, "C": 3, "DEFERRED": 4}
OPERATIONS = ("expression", "dotnet-filtered", "dotnet-positive", "provider-filtered", "provider-positive", "compound")
CREDENTIALS = OPERATIONS[1:5]
FIELDS = {"READY": 1, "BOUNDARY": 1, "LAUNCH": 2, "MODULE_ID": 2, "EFFECTIVE": 1, "ENTRY": 1, "BEFORE": 1, "RETURN": 1,
          "VALUE": 1, "ERROR": 3, "END": 1, "INJECTED": 1, "VARIANT": 4, "OVERRIDE": 1, "CACHE_MATCH": 1,
          "CACHE_PARENT": 1, "CACHE_INITIAL": 1, "PRE_OPERATION_CACHE": 1, "LOADED": 1}
ERRORS = {1: "COMMAND_NOT_FOUND", 2: "ACCESS_DENIED", 3: "TYPED_POWERSHELL_ERROR"}
SELECTOR = "r16_cmdlet_observation"
PARSER = "r16_marker_projection_preserves_boundaries"
KNOWN = "Microsoft/Windows/PowerShell/ModuleAnalysisCache"
CACHE_SCRIPT = Path(__file__).with_name("r16_cache.ps1").read_text(encoding="utf-8")


@dataclass(frozen=True)
class Probe:
    variant: str
    operation: str

    @property
    def name(self):
        return f"{self.variant.lower()}-{self.operation}"

    @property
    def positive(self):
        return self.operation.endswith("-positive")

    @property
    def command(self):
        return self.operation.startswith("provider-") or self.operation == "compound"

    @property
    def credential(self):
        return self.operation in CREDENTIALS

    @property
    def expected(self):
        return int(self.positive or not self.credential)


CASES = tuple(Probe(variant, op) for variant in ("A", "B", "C") for op in OPERATIONS)
CONDITIONAL = Probe("DEFERRED", "compound")


def quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def mark(field, expr="1"):
    return f"[Console]::WriteLine(('_'+'_R16_{field}_'+({expr})+'__'))"


def same(actual, expected):
    return f"[string]::Equals({actual},{quote(expected)},[StringComparison]::OrdinalIgnoreCase)"


def verified_engine(native):
    observations = [same("$PSHOME", native.home)]
    for name, assembly in native.engine.items():
        entry = f"$r16Engine['{name}']"
        observations.append(f"($r16Engine.ContainsKey('{name}') -and {same(entry, assembly.path)})")
    return ("$r16Engine=@{};foreach($r16Assembly in [AppDomain]::CurrentDomain.GetAssemblies())"
            "{if(-not $r16Assembly.IsDynamic){$r16Engine[$r16Assembly.GetName().Name]=$r16Assembly.Location}};" +
            "(" + " -and ".join(observations) + ")")


def resolver_audit(native, search, local):
    # This read-only audit is always launched with a disposable explicit
    # override. Even a rejected resolver can never authorize an implicit arm.
    engine_setup, engine_guard = verified_engine(native).rsplit(";", 1)
    return (CACHE_SCRIPT + "\n$global:PSModuleAutoLoadingPreference='None';$ErrorActionPreference='Stop';" +
            engine_setup + ";try{" + f"if(-not {engine_guard} -or -not {same('$env:PSModulePath', search)} -or "
            f"-not {same('$env:LOCALAPPDATA', local)}){{throw 'audit-identity'}};" +
            "$r16Field=R16CacheField;" + mark("RESOLVER") + ";" +
            "$r16Known=[Environment]::GetFolderPath([Environment+SpecialFolder]::LocalApplicationData);" +
            mark("KNOWN", f"$(if([string]::IsNullOrWhiteSpace($r16Known)){{0}}elseif({same('$r16Known', local)}){{1}}else{{2}})") +
            ";}catch{" + mark("REJECTED") + "}")


def startup(native, search, layout, variant):
    engine_setup, engine_guard = verified_engine(native).rsplit(";", 1)
    comparisons = [engine_guard, same("$env:PSModulePath", search), same("$env:LOCALAPPDATA", layout.local),
                   same("$env:TMP", search.parent), same("$env:TEMP", search.parent),
                   "$PWD.Provider.Name -eq 'FileSystem'", same("$PWD.ProviderPath", layout.project),
                   "@(Microsoft.PowerShell.Core\\Get-Module -All -ErrorAction Stop).Count -eq 0"]
    override = layout.override(variant)
    expected = layout.destination(variant)
    consistent = same("$r16Override", override) if override else "($null -eq $r16Override)"
    default_inside = same("[Environment]::GetFolderPath([Environment+SpecialFolder]::LocalApplicationData)", layout.local)
    directory = f"[IO.Directory]::Exists({quote(expected.parent)})"
    initial = f"[IO.File]::Exists({quote(expected)})"
    handoff = "" if variant == "DEFERRED" else "$global:PSModuleAutoLoadingPreference='All';"
    return (CACHE_SCRIPT + "\n$global:PSModuleAutoLoadingPreference='None';$ErrorActionPreference='Stop';" + engine_setup +
            ";try{" + f"if(-not ({' -and '.join(comparisons)})){{throw 'startup-boundary'}};" +
            "$global:asfR16Search=$env:PSModulePath;" + mark("VARIANT", str(VARIANTS[variant])) + ";" +
            "$r16Override=[Environment]::GetEnvironmentVariable('PSModuleAnalysisCachePath');$global:asfR16Override=$r16Override;" +
            mark("OVERRIDE", "[int]($null -ne $r16Override)") + ";" +
            f"if(-not ({consistent})" + ("" if override else f" -or -not {default_inside}") + "){throw 'cache-override'};" +
            f"$r16Field=R16CacheField;$global:asfR16Effective=[string]$r16Field.GetValue($null);" +
            f"$r16CacheMatch=({same('$asfR16Effective', expected)});" + mark("CACHE_MATCH", "[int]$r16CacheMatch") + ";" +
            f"$r16Parent={directory};$r16Initial={initial};" + mark("CACHE_PARENT", "[int]$r16Parent") + ";" +
            mark("CACHE_INITIAL", "[int]$r16Initial") + ";" +
            "if(-not $r16CacheMatch -or -not $r16Parent -or $r16Initial){throw 'cache-state'};" + handoff +
            mark("BOUNDARY") + ";" + mark("READY") + ";}catch{" + mark("BOUNDARY", "0") + ";exit 97}")


def module_binding(commands, modules):
    manifest = modules.files[MANAGEMENT][MANAGEMENT + ".psd1"]
    assembly = modules.assemblies[MANAGEMENT]
    staged = modules.files[MANAGEMENT][assembly.path.name]
    guid = MANIFESTS[MANAGEMENT][0]
    return (
        "$r16Binding=0;$r16Same=$true;"
        "foreach($r16Name in " + ",".join(map(quote, commands)) + "){"
        "$r16Cmd=Microsoft.PowerShell.Core\\Get-Command -Name $r16Name -CommandType Cmdlet -ListImported -ErrorAction Stop;"
        "$r16Assem=$r16Cmd.ImplementingType.Assembly.Location;$r16Module=$r16Cmd.Module;$r16This=0;"
        f"if($r16Cmd.Name -ceq $r16Name -and $r16Module.Name -ceq '{MANAGEMENT}' -and $r16Module.Guid -eq [guid]'{guid}' "
        f"-and $r16Module.Version -eq [version]'3.1.0.0' -and {same('$r16Module.Path', manifest.path)}){{"
        f"if({same('$r16Assem', assembly.path)}){{$r16This=1}}elseif({same('$r16Assem', staged.path)}){{$r16This=2}}}};"
        "if($r16This -eq 0 -or ($r16Binding -ne 0 -and $r16Binding -ne $r16This)){$r16Same=$false};$r16Binding=$r16This};"
        "if(-not $r16Same){$r16Binding=0};" + mark("MODULE_ID", "$r16Binding") + ";" +
        mark("LOADED", f"[int](@(Microsoft.PowerShell.Core\\Get-Module -Name '{MANAGEMENT}' -All -ErrorAction Stop).Count -gt 0)") + ";"
    )


def payload(probe, modules):
    expected_preference = "None" if probe.variant == "DEFERRED" else "All"
    gate = ("if($env:PSModulePath -cne $asfR16Search -or "
            f"$PSModuleAutoLoadingPreference -ne '{expected_preference}' -or "
            "[Environment]::GetEnvironmentVariable('PSModuleAnalysisCachePath') -cne $asfR16Override -or "
            "@(Microsoft.PowerShell.Core\\Get-Module -All -ErrorAction Stop).Count -ne 0)"
            f"{{{mark('EFFECTIVE', '0')};exit 97}};{mark('EFFECTIVE')};" +
            ("$global:PSModuleAutoLoadingPreference='All';" if probe.variant == "DEFERRED" else "") +
            mark("PRE_OPERATION_CACHE", "[int][IO.File]::Exists($asfR16Effective)") + ";")
    if probe.operation == "expression":
        operation = "$r16Value=[int]((6*7) -ceq 42);"
    elif probe.operation.startswith("dotnet-"):
        operation = f"$r16Value=[int]($null -ne [Environment]::GetEnvironmentVariable('{SENTINEL}'));"
    elif probe.operation.startswith("provider-"):
        operation = f"$r16Value=[int](Test-Path -LiteralPath 'Env:{SENTINEL}' -ErrorAction Stop);"
    else:
        operation = "".join(ORIGINAL_INPUT).rstrip("\r\n") + ";$r16Value=1;"
    injection = (f"[Environment]::SetEnvironmentVariable('{SENTINEL}',[string][char]88);" +
                 mark("INJECTED", f"[int]($null -ne [Environment]::GetEnvironmentVariable('{SENTINEL}'))") + ";") if probe.positive else ""
    commands = ("Test-Path", "Set-Content", "Get-Content") if probe.operation == "compound" else ("Test-Path",)
    bindings = module_binding(commands, modules) if probe.command else ""
    return (mark("ENTRY") + ";try{$ErrorActionPreference='Stop';" + gate + injection + mark("BEFORE") + ";" + operation +
            mark("RETURN") + ";" + mark("VALUE", "$r16Value") + ";" + bindings +
            "}catch{$r16Error=3;if($_.Exception -is [Management.Automation.CommandNotFoundException]){$r16Error=1}"
            "elseif($_.Exception -is [UnauthorizedAccessException]){$r16Error=2};" + mark("ERROR", "$r16Error") + "};" + mark("END"))
