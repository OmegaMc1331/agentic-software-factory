param([string]$ExpectedRoot, [string]$SystemModules, [string]$MachineModules, [string]$PrivateCache,
      [string]$SyntheticRoots = '')

# Only numeric projections cross this process boundary. Inspect ancestors from
# the drive down and stop on a link before touching the next descendant.
function SendR15([string]$Name, [int]$Value) {
    [Console]::WriteLine(('_' + '_R15_' + $Name + '_' + $Value + '__'))
}
function RootR15([string]$Item, [int]$Ordinal, [bool]$SkipInventory = $false) {
    $row = @{
        ordinal = $Ordinal; category = 8; absolute = 0; existence = 0; object = 0; locality = 0
        canonical = 0; rootReparse = 0; ancestorReparse = 0; system = 0; machine = 0; profile = 0; other = 0
        entries = 0; scanned = 0; shadow = 0; childReparse = 0; reasons = 0
    }
    if ($Item.StartsWith('\\')) {
        $row.category = 6; $row.locality = 2; $row.absolute = 1; $row.reasons = 2
        return $row
    }
    if ($Item -notmatch '^[A-Za-z]:\\') {
        $row.category = 7; $row.reasons = 1
        return $row
    }
    $row.absolute = 1
    try { $full = [IO.Path]::GetFullPath($Item) }
    catch {
        $row.category = 7; $row.canonical = 2; $row.reasons = 1024
        return $row
    }
    $row.canonical = 1
    $driveRoot = [IO.Path]::GetPathRoot($full)
    $full = if ($full.Length -gt $driveRoot.Length) { $full.TrimEnd('\') } else { $driveRoot }
    $eq = [StringComparison]::OrdinalIgnoreCase
    try {
        $drive = [IO.DriveInfo]::new($driveRoot).DriveType
        if ($drive -eq 'Network') {
            $row.category = 6; $row.locality = 2; $row.reasons = 2
            return $row
        }
        if ($drive -in @('Unknown', 'NoRootDirectory')) {
            $row.reasons = 256
            return $row
        }
        $row.locality = 1
        $row.system = [int][string]::Equals($full, $SystemModules, $eq)
        $row.machine = [int][string]::Equals($full, $MachineModules, $eq)
        $row.profile = [int]($env:USERPROFILE -and $full.StartsWith(($env:USERPROFILE.TrimEnd('\') + '\'), $eq))
        $row.other = [int]($full -match '(?i)[\\/]PowerShell[\\/]([67][\\/]|Modules$)')
        $row.category = if ($row.system) { 1 } elseif ($row.machine) { 2 } elseif ($row.profile) { 3 }
                        elseif ($row.other) { 4 } else { 5 }

        $parts = [Collections.Generic.List[string]]::new()
        $parent = [IO.DirectoryInfo]::new($full)
        while ($null -ne $parent) {
            $parts.Add($parent.FullName)
            $parent = $parent.Parent
        }
        for ($i = $parts.Count - 1; $i -ge 0; --$i) {
            try { $attributes = [IO.File]::GetAttributes($parts[$i]) }
            catch {
                $cause = $_.Exception
                while ($null -ne $cause.InnerException) { $cause = $cause.InnerException }
                if ($cause -is [IO.FileNotFoundException] -or $cause -is [IO.DirectoryNotFoundException]) {
                    $row.existence = 2
                } else { $row.reasons = 256 }
                return $row
            }
            if ($attributes -band [IO.FileAttributes]::ReparsePoint) {
                if ($i -eq 0) { $row.rootReparse = 1; $row.existence = 1; $row.object = 3; $row.reasons = 4 }
                else { $row.ancestorReparse = 1; $row.reasons = 8 }
                return $row
            }
            if (-not ($attributes -band [IO.FileAttributes]::Directory)) {
                if ($i -eq 0) { $row.existence = 1; $row.object = 2; $row.reasons = 16 }
                else { $row.existence = 2 }
                return $row
            }
        }
        $row.existence = 1; $row.object = 1
        if ($row.system -or $SkipInventory) { return $row } # D14 handles the system directory before inventory.
        $row.scanned = 2
        foreach ($child in [IO.DirectoryInfo]::new($full).EnumerateFileSystemInfos()) {
            if ($row.entries -eq 256) { $row.reasons = $row.reasons -bor 512; return $row }
            ++$row.entries
            if (-not $row.machine) { $row.reasons = $row.reasons -bor 32 }
            if ($child.Name -match '^Microsoft\.PowerShell\.(Core|Management|Utility)(\.|$)') {
                $row.shadow = 1; $row.reasons = $row.reasons -bor 128
            }
            if ($child.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                $row.childReparse = 1; $row.reasons = $row.reasons -bor 64
            }
        }
        $row.scanned = 1
    } catch { $row.reasons = $row.reasons -bor 256 }
    return $row
}

SendR15 ENTRY 1
SendR15 BEFORE 1
$version = $PSVersionTable.PSVersion
SendR15 MAJOR $version.Major
SendR15 MINOR $version.Minor
SendR15 BUILD $version.Build
SendR15 REVISION $version.Revision
SendR15 DESKTOP ([int]($PSVersionTable.PSEdition -eq 'Desktop'))
SendR15 BITS ([IntPtr]::Size * 8)
SendR15 CONSOLE ([int]($Host.Name -eq 'ConsoleHost'))
SendR15 INPUT_REDIRECTED ([int][Console]::IsInputRedirected)
SendR15 OUTPUT_REDIRECTED ([int][Console]::IsOutputRedirected)
$initialAuto = switch ([string]$PSModuleAutoLoadingPreference) {
    '' { 0 }
    'All' { 1 }
    'ModuleQualified' { 2 }
    'None' { 3 }
    default { 4 }
}
SendR15 AUTO $initialAuto
$PSModuleAutoLoadingPreference = 'None'
$rootOK = $PWD.Provider.Name -eq 'FileSystem' -and [string]::Equals(
    $PWD.ProviderPath, $ExpectedRoot, [StringComparison]::OrdinalIgnoreCase)
SendR15 AUTHORIZED_ROOT ([int]$rootOK)
$local = [string]::Equals($env:LOCALAPPDATA, $PrivateCache, [StringComparison]::OrdinalIgnoreCase)
SendR15 LOCALAPPDATA ([int]$local)
$cacheDefault = [string]::IsNullOrEmpty($env:PSModuleAnalysisCachePath)
SendR15 CACHE_DEFAULT ([int]$cacheDefault)
$writable = $false
if ($local) {
    $cache = RootR15 $PrivateCache 1 $true
    if ($cache.object -eq 1 -and $cache.reasons -eq 0) {
        $proof = [IO.Path]::Combine($PrivateCache, 'directory-probe')
        try {
            $stream = [IO.File]::Open($proof, [IO.FileMode]::CreateNew)
            try { $stream.WriteByte(42) } finally { $stream.Dispose() }
            $bytes = [IO.File]::ReadAllBytes($proof)
            $writable = $bytes.Length -eq 1 -and $bytes[0] -eq 42
            [IO.File]::Delete($proof)
        } catch { $writable = $false }
    }
}
SendR15 CACHE_WRITABLE ([int]$writable)

$path = if ($SyntheticRoots -ne '') { $SyntheticRoots } else { $env:PSModulePath }
$pathPresent = -not [string]::IsNullOrEmpty($path)
SendR15 MODULEPATH ([int]$pathPresent)
$rootCount = 0
$limit = $false
$system = $profileRoot = $otherVersion = $network = $inaccessible = $untrusted = $shadow = $false
$keys = @('ordinal','category','absolute','existence','object','locality','canonical','rootReparse','ancestorReparse',
          'system','machine','profile','other','entries','scanned','shadow','childReparse','reasons')
if ($pathPresent) {
    foreach ($item in $path.Split(';')) {
        if ([string]::IsNullOrWhiteSpace($item)) { continue }
        if ($rootCount -eq 32) { $limit = $true; $inaccessible = $true; break }
        $row = RootR15 $item (++$rootCount)
        $values = foreach ($key in $keys) { [string]$row[$key] }
        [Console]::WriteLine(('_' + '_R15_ROOT_ROW_' + [string]::Join(',', [string[]]$values) + '__'))
        $system = $system -or ($row.system -and $row.object -eq 1)
        if (-not ($row.rootReparse -or $row.ancestorReparse)) {
            $profileRoot = $profileRoot -or $row.profile
            $otherVersion = $otherVersion -or $row.other
        }
        $network = $network -or ($row.reasons -band 2)
        $inaccessible = $inaccessible -or ($row.reasons -band (256 + 512 + 1024))
        $untrusted = $untrusted -or ($row.reasons -band (1 + 4 + 8 + 16 + 32 + 64))
        $shadow = $shadow -or $row.shadow
    }
}
SendR15 ROOTS $rootCount
SendR15 ROOT_LIMIT ([int]$limit)
SendR15 SYSTEM ([int]$system)
SendR15 PROFILE_ROOT ([int]$profileRoot)
SendR15 OTHER_VERSION ([int]$otherVersion)
SendR15 NETWORK ([int]$network)
SendR15 INACCESSIBLE ([int]$inaccessible)
SendR15 UNTRUSTED ([int]$untrusted)
SendR15 SHADOW ([int]$shadow)
$safe = $rootOK -and $system -and $local -and $writable -and -not (
    $network -or $inaccessible -or $untrusted -or $shadow)
SendR15 DISCOVERY_SAFE ([int]$safe)
SendR15 RETURN 1
SendR15 VALUE ([int]$safe)
SendR15 END 1
