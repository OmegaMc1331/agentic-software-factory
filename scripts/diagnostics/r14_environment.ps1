param([string]$ExpectedRoot, [string]$SystemModules, [string]$MachineModules, [string]$PrivateCache)

# This startup audit loads no PowerShell modules. Child values and paths remain private.
function SendR14([string]$Name, [int]$Value) {
    [Console]::WriteLine(('_' + '_R14_' + $Name + '_' + $Value + '__'))
}
function LinkedR14([IO.DirectoryInfo]$Item) {
    while ($null -ne $Item) {
        if ($Item.Exists -and ($Item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            return $true
        }
        $Item = $Item.Parent
    }
    return $false
}

SendR14 ENTRY 1
SendR14 BEFORE 1
$version = $PSVersionTable.PSVersion
SendR14 MAJOR $version.Major
SendR14 MINOR $version.Minor
SendR14 BUILD $version.Build
SendR14 REVISION $version.Revision
SendR14 DESKTOP ([int]($PSVersionTable.PSEdition -eq 'Desktop'))
SendR14 BITS ([IntPtr]::Size * 8)
SendR14 CONSOLE ([int]($Host.Name -eq 'ConsoleHost'))
SendR14 INPUT_REDIRECTED ([int][Console]::IsInputRedirected)
SendR14 OUTPUT_REDIRECTED ([int][Console]::IsOutputRedirected)
$preference = switch ([string]$PSModuleAutoLoadingPreference) {
    '' { 0 }
    'All' { 1 }
    'ModuleQualified' { 2 }
    'None' { 3 }
    default { 4 }
}
SendR14 AUTO $preference
$rootOK = $PWD.Provider.Name -eq 'FileSystem' -and [string]::Equals(
    $PWD.ProviderPath, $ExpectedRoot, [StringComparison]::OrdinalIgnoreCase)
SendR14 AUTHORIZED_ROOT ([int]$rootOK)
SendR14 PROFILE ([int][IO.Directory]::Exists($env:USERPROFILE))
$local = [string]::Equals($env:LOCALAPPDATA, $PrivateCache, [StringComparison]::OrdinalIgnoreCase)
SendR14 LOCALAPPDATA ([int]$local)
SendR14 CACHE_CATEGORY ([int]$local + [int](-not [string]::IsNullOrEmpty($env:PSModuleAnalysisCachePath)))
$writable = $false
if ($local -and -not (LinkedR14 ([IO.DirectoryInfo]::new($PrivateCache)))) {
    $proof = [IO.Path]::Combine($PrivateCache, 'directory-probe')
    try {
        $stream = [IO.File]::Open($proof, [IO.FileMode]::CreateNew)
        try { $stream.WriteByte(42) } finally { $stream.Dispose() }
        $bytes = [IO.File]::ReadAllBytes($proof)
        $writable = $bytes.Length -eq 1 -and $bytes[0] -eq 42
        [IO.File]::Delete($proof)
    } catch { $writable = $false }
}
SendR14 CACHE_WRITABLE ([int]$writable)
$pathPresent = -not [string]::IsNullOrEmpty($env:PSModulePath)
SendR14 MODULEPATH ([int]$pathPresent)
$rootCount = 0
$system = $profileRoot = $otherVersion = $network = $inaccessible = $untrusted = $shadow = $false
if ($pathPresent) {
    foreach ($item in $env:PSModulePath.Split(';')) {
        if ([string]::IsNullOrWhiteSpace($item)) { continue }
        ++$rootCount
        if ($rootCount -gt 32) { $inaccessible = $true; break }
        if ($item.StartsWith('\\')) { $network = $true; continue }
        if ($item -notmatch '^[A-Za-z]:\\') { $untrusted = $true; continue }
        try {
            $full = [IO.Path]::GetFullPath($item).TrimEnd('\')
            if ([IO.DriveInfo]::new([IO.Path]::GetPathRoot($full)).DriveType -eq 'Network') {
                $network = $true
                continue
            }
            $directory = [IO.DirectoryInfo]::new($full)
            if (LinkedR14 $directory) { $untrusted = $true; continue }
            if ($env:USERPROFILE -and $full.StartsWith(
                ($env:USERPROFILE.TrimEnd('\') + '\'), [StringComparison]::OrdinalIgnoreCase)) { $profileRoot = $true }
            if ($full -match '(?i)[\\/]PowerShell[\\/]([67][\\/]|Modules$)') { $otherVersion = $true }
            if ([string]::Equals($full, $SystemModules, [StringComparison]::OrdinalIgnoreCase)) {
                $system = $directory.Exists
                continue
            }
            try {
                $attributes = [IO.File]::GetAttributes($full)
            } catch {
                $cause = $_.Exception
                while ($null -ne $cause.InnerException) { $cause = $cause.InnerException }
                if ($cause -isnot [IO.FileNotFoundException] -and $cause -isnot [IO.DirectoryNotFoundException]) {
                    $inaccessible = $true
                }
                continue
            }
            if (-not ($attributes -band [IO.FileAttributes]::Directory)) { $untrusted = $true; continue }
            $machine = [string]::Equals($full, $MachineModules, [StringComparison]::OrdinalIgnoreCase)
            $seen = 0
            foreach ($child in $directory.EnumerateFileSystemInfos()) {
                if (++$seen -gt 256) { $inaccessible = $true; break }
                if ($child.Name -match '^Microsoft\.PowerShell\.(Core|Management|Utility)(\.|$)') {
                    $shadow = $true
                }
                if (-not $machine -or ($child.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                    $untrusted = $true
                }
            }
        } catch { $inaccessible = $true }
    }
}
SendR14 ROOTS ([Math]::Min($rootCount, 32))
SendR14 SYSTEM ([int]$system)
SendR14 PROFILE_ROOT ([int]$profileRoot)
SendR14 OTHER_VERSION ([int]$otherVersion)
SendR14 NETWORK ([int]$network)
SendR14 INACCESSIBLE ([int]$inaccessible)
SendR14 UNTRUSTED ([int]$untrusted)
SendR14 SHADOW ([int]$shadow)
$safe = $rootOK -and $system -and $local -and $writable -and -not (
    $network -or $inaccessible -or $untrusted -or $shadow)
SendR14 DISCOVERY_SAFE ([int]$safe)
SendR14 RETURN 1
SendR14 VALUE ([int]$safe)
SendR14 END 1
