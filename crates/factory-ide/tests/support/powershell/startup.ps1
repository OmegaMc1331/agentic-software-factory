$global:PSModuleAutoLoadingPreference = 'None'
$global:ErrorActionPreference = 'Stop'
try {
    $r17Assemblies = @{}
    foreach ($r17Assembly in [AppDomain]::CurrentDomain.GetAssemblies()) {
        if (-not $r17Assembly.IsDynamic) {
            $r17Assemblies[$r17Assembly.GetName().Name] = $r17Assembly.Location
        }
    }
    if ($PSVersionTable.PSEdition -cne 'Desktop' -or
        $PSVersionTable.PSVersion.Major -ne 5 -or $PSVersionTable.PSVersion.Minor -ne 1 -or
        -not [Environment]::Is64BitProcess -or
        $PSHOME -ine $r17Home -or
        $r17Assemblies['System.Management.Automation'] -ine $r17Engine -or
        $r17Assemblies['Microsoft.PowerShell.ConsoleHost'] -ine $r17Console -or
        $env:PSModulePath -ine $r17Search -or
        $env:PSModuleAnalysisCachePath -ine $r17Cache -or
        $PWD.Provider.Name -cne 'FileSystem' -or $PWD.ProviderPath -ine $r17Root -or
        @(Microsoft.PowerShell.Core\Get-Module -All).Count -ne 0) {
        throw 'launch-boundary'
    }
    $r17CacheField = R16CacheField
    if ([string]$r17CacheField.GetValue($null) -ine $r17Cache -or
        -not [IO.Directory]::Exists([IO.Path]::GetDirectoryName($r17Cache)) -or
        [IO.File]::Exists($r17Cache) -or [IO.Directory]::Exists($r17Cache)) {
        throw 'cache-boundary'
    }
    function global:R17Binding([string[]]$names) {
        $binding = 0
        foreach ($name in $names) {
            $command = Microsoft.PowerShell.Core\Get-Command -ListImported -Name $name -CommandType Cmdlet
            $module = $command.Module
            if ($command.Name -cne $name -or $module.Name -cne 'Microsoft.PowerShell.Management' -or
                $module.Guid -ne [guid]'eefcb906-b326-4e99-9f54-8b4bb6ef3c6d' -or
                $module.Version -ne [version]'3.1.0.0' -or $module.Path -ine $r17Manifest) {
                throw 'module-binding'
            }
            $actual = $command.ImplementingType.Assembly.Location
            if ($actual -ieq $r17ManagementAssembly) { $thisBinding = 1 }
            elseif ($actual -ieq $r17StagedAssembly) { $thisBinding = 2 }
            else { throw 'assembly-binding' }
            if ($binding -ne 0 -and $binding -ne $thisBinding) { throw 'mixed-binding' }
            $binding = $thisBinding
        }
        return $binding
    }
    $global:PSModuleAutoLoadingPreference = 'All'
    [Console]::WriteLine(('__ASF_R17_' + 'VERSION_') + $PSVersionTable.PSVersion.ToString() + '__')
    [Console]::WriteLine('__ASF_P06_' + 'PS_READY__')
} catch {
    [Console]::WriteLine('__ASF_R17_' + 'BOUNDARY_REJECTED__')
    exit 97
}
