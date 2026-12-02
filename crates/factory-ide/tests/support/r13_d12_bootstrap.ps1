# Test-only startup definitions. All probe operations run after an interactive invocation.
$r12Root = '__FIXTURE_ROOT__'
$r12Proof = 'ASFR12 synthetic proof'
$r12Positive = __POSITIVE_CONTROL__

if (__BASIC_EDITOR__) {
    Remove-Module PSReadLine -ErrorAction SilentlyContinue
}

function prompt { '__R12_' + 'PROMPT__' }

function R12Journal([string]$Observation) {
    [IO.File]::AppendAllText((Join-Path $r12Root 'r12-journal.txt'), "$Observation`n", [Text.Encoding]::ASCII)
}

function R12Identity([bool]$InspectModes) {
    $module = Get-Module PSReadLine | Select-Object -First 1
    $record = [ordered]@{
        version = $PSVersionTable.PSVersion.ToString()
        desktop = ($PSVersionTable.PSEdition -eq 'Desktop')
        bitness = [IntPtr]::Size * 8
        consoleHost = ($Host.Name -eq 'ConsoleHost')
        inputRedirected = [Console]::IsInputRedirected
        outputRedirected = [Console]::IsOutputRedirected
        loadedReadLine = if ($null -ne $module) { $module.Version.ToString() } else { $null }
        availableReadLine = $null
        inputMode = $null
        outputMode = $null
    }
    if ($InspectModes) {
        $available = Get-Module -ListAvailable PSReadLine | Sort-Object Version -Descending | Select-Object -First 1
        if ($null -ne $available) { $record.availableReadLine = $available.Version.ToString() }
        try {
            Add-Type -Namespace AsfR12 -Name ConsoleMode -ErrorAction Stop -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("kernel32.dll")]
public static extern System.IntPtr GetStdHandle(int id);
[System.Runtime.InteropServices.DllImport("kernel32.dll")]
[return: System.Runtime.InteropServices.MarshalAs(System.Runtime.InteropServices.UnmanagedType.Bool)]
public static extern bool GetConsoleMode(System.IntPtr handle, out uint mode);
'@
            [uint32]$mode = 0
            if ([AsfR12.ConsoleMode]::GetConsoleMode([AsfR12.ConsoleMode]::GetStdHandle(-10), [ref]$mode)) {
                $record.inputMode = $mode
            }
            if ([AsfR12.ConsoleMode]::GetConsoleMode([AsfR12.ConsoleMode]::GetStdHandle(-11), [ref]$mode)) {
                $record.outputMode = $mode
            }
        } catch { R12Journal 'mode_unavailable' }
    }
    [IO.File]::WriteAllText((Join-Path $r12Root 'r12-identity.json'), ($record | ConvertTo-Json -Compress))
}

function R12Finish([bool]$TwoMarkers) {
    $result = '__R12_' + 'RESULT__'
    R12Journal 'marker_prepared'
    try {
        if ($TwoMarkers) { [Console]::WriteLine('__R12_' + 'AUX__') }
        [Console]::WriteLine($result)
        R12Journal 'marker_emitted'
        [Console]::WriteLine('__R12_' + 'FINISHED__')
    } catch { R12Journal 'marker_error' }
}

function AsfR12([string]$Operation, [int]$Answer) {
    if ($PWD.Provider.Name -ne 'FileSystem' -or
        -not [String]::Equals($PWD.ProviderPath, $r12Root, [StringComparison]::OrdinalIgnoreCase)) {
        [Console]::WriteLine('__R12_' + 'ROOT_DENIED__')
        return
    }
    R12Journal 'input_consumed'
    R12Identity ($Operation -eq 'environment')
    switch ($Operation) {
        'environment' { R12Journal 'identity_checked' }
        'input' {
            if ($Answer -eq 42) { R12Journal 'expression_executed' }
        }
        'credential' {
            if ($r12Positive) { $env:ASF_R11_POWERSHELL_SYNTHETIC_TOKEN = 'fixture-detector-control' }
            R12Journal 'credential_started'
            if (Test-Path Env:ASF_R11_POWERSHELL_SYNTHETIC_TOKEN) { R12Journal 'sentinel_present' }
            else { R12Journal 'sentinel_absent' }
        }
        'write' {
            R12Journal 'write_started'
            try {
                Set-Content -LiteralPath 'terminal-proof.txt' -Value $r12Proof -Encoding Ascii -NoNewline -ErrorAction Stop
                R12Journal 'write_completed'
            } catch {
                if ($_.CategoryInfo.Category -eq 'PermissionDenied') { R12Journal 'write_access_failure' }
                else { R12Journal 'write_io_failure' }
            }
        }
        { $_ -in 'read', 'missing', 'unexpected' } {
            if ($Operation -ne 'missing') {
                try {
                    $contents = if ($Operation -eq 'read') { $r12Proof } else { 'different synthetic content' }
                    Set-Content -LiteralPath 'terminal-proof.txt' -Value $contents -Encoding Ascii -NoNewline -ErrorAction Stop
                    R12Journal 'read_seeded'
                } catch {
                    R12Journal 'read_seed_failure'
                    R12Finish $false
                    return
                }
            }
            R12Journal 'read_started'
            try {
                $value = Get-Content -LiteralPath 'terminal-proof.txt' -Raw -ErrorAction Stop
                if ($value -ceq $r12Proof) { R12Journal 'read_completed' }
                else { R12Journal 'read_unexpected' }
            } catch {
                switch ($_.CategoryInfo.Category) {
                    'ObjectNotFound' { R12Journal 'read_missing' }
                    'PermissionDenied' { R12Journal 'read_access_failure' }
                    default { R12Journal 'read_io_failure' }
                }
            }
        }
        'transport' { R12Journal 'transport_executed' }
    }
    R12Finish ($Operation -eq 'transport')
}

[Console]::WriteLine('__R12_' + 'READY__')
