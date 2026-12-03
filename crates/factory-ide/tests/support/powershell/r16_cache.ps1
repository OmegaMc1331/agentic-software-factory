# Read the cache resolver's IL without invoking it. Admit only the observed
# Windows PowerShell 5.1 initializer: process override, otherwise the native
# LocalApplicationData known folder plus the fixed relative cache filename.
function R16CacheField {
    $assembly = [psobject].Assembly
    $type = $assembly.GetType('System.Management.Automation.AnalysisCacheData', $true)
    $initializer = $type.TypeInitializer
    $body = $initializer.GetMethodBody()
    $il = $body.GetILAsByteArray()
    $opcodes = @{
        0 = 0x72; 5 = 0x28; 10 = 0x25; 11 = 0x2d; 12 = 18; 13 = 0x26; 14 = 0x1f
        15 = 28; 16 = 0x28; 21 = 0x72; 26 = 0x28; 31 = 0x80; 36 = 0x2a
    }
    if ($il.Length -ne 37 -or $body.LocalVariables.Count -ne 0 -or $body.ExceptionHandlingClauses.Count -ne 0) {
        throw 'resolver-shape'
    }
    foreach ($index in $opcodes.Keys) {
        if ($il[$index] -ne $opcodes[$index]) { throw 'resolver-shape' }
    }
    $metadata = $initializer.Module
    $getter = $metadata.ResolveMethod([BitConverter]::ToInt32($il, 6))
    $folder = $metadata.ResolveMethod([BitConverter]::ToInt32($il, 17))
    $combine = $metadata.ResolveMethod([BitConverter]::ToInt32($il, 27))
    $field = $metadata.ResolveField([BitConverter]::ToInt32($il, 32))
    if ($metadata.ResolveString([BitConverter]::ToInt32($il, 1)) -cne 'PSModuleAnalysisCachePath' -or
        $metadata.ResolveString([BitConverter]::ToInt32($il, 22)) -cne 'Microsoft\Windows\PowerShell\ModuleAnalysisCache' -or
        $getter.DeclaringType -ne [Environment] -or $getter.ToString() -cne 'System.String GetEnvironmentVariable(System.String)' -or
        $folder.DeclaringType -ne [Environment] -or $folder.ToString() -cne 'System.String GetFolderPath(SpecialFolder)' -or
        $combine.DeclaringType -ne [IO.Path] -or $combine.ToString() -cne 'System.String Combine(System.String, System.String)' -or
        $field.DeclaringType -ne $type -or $field.Name -cne 'cacheStoreLocation' -or
        $field.FieldType -ne [string] -or -not $field.IsStatic) {
        throw 'resolver-members'
    }
    return $field
}
