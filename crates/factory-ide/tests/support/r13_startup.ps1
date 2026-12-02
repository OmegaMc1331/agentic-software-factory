$r13Root = '__FIXTURE_ROOT__'
[Console]::WriteLine('__ASF_P06_' + 'PS_READY__')

function R13StartupField([string]$Name, [string]$Value) {
    [Console]::WriteLine('__R13_ID_' + $Name + '=' + $Value + '__')
}

try { R13StartupField 'version' ($PSVersionTable.PSVersion.ToString()) }
catch { R13StartupField 'version' 'unavailable' }
try {
    if ($PSVersionTable.PSEdition -eq 'Desktop') { R13StartupField 'edition' 'desktop' }
    elseif ($PSVersionTable.PSEdition -eq 'Core') { R13StartupField 'edition' 'core' }
    else { R13StartupField 'edition' 'other' }
} catch { R13StartupField 'edition' 'unavailable' }
try { R13StartupField 'bitness' ([IntPtr]::Size * 8) }
catch { R13StartupField 'bitness' 'unavailable' }
try {
    if ($Host.Name -eq 'ConsoleHost') { R13StartupField 'host' 'console' }
    else { R13StartupField 'host' 'other' }
} catch { R13StartupField 'host' 'unavailable' }
try { R13StartupField 'stdin' ([int][Console]::IsInputRedirected) }
catch { R13StartupField 'stdin' 'unavailable' }
try { R13StartupField 'stdout' ([int][Console]::IsOutputRedirected) }
catch { R13StartupField 'stdout' 'unavailable' }
try {
    $module = Get-Module PSReadLine -ErrorAction Stop | Select-Object -First 1
    if ($module) { R13StartupField 'loaded' ($module.Version.ToString()) }
    else { R13StartupField 'loaded' 'none' }
} catch { R13StartupField 'loaded' 'unavailable' }
try {
    $module = Get-Module -ListAvailable PSReadLine -ErrorAction Stop | Sort-Object Version -Descending | Select-Object -First 1
    if ($module) { R13StartupField 'available' ($module.Version.ToString()) }
    else { R13StartupField 'available' 'none' }
} catch { R13StartupField 'available' 'unavailable' }

try {
    if (Test-Path Env:ASF_R11_POWERSHELL_SYNTHETIC_TOKEN -ErrorAction Stop) {
        [Console]::WriteLine('__R13_CRED_' + 'PRESENT__')
    } else { [Console]::WriteLine('__R13_CRED_' + 'ABSENT__') }
} catch { [Console]::WriteLine('__R13_CRED_' + 'UNAVAILABLE__') }
try {
    if ($PWD.Provider.Name -eq 'FileSystem' -and [String]::Equals($PWD.ProviderPath, $r13Root, [StringComparison]::OrdinalIgnoreCase)) {
        R13StartupField 'root' 'authorized'
    } else { R13StartupField 'root' 'denied' }
} catch { R13StartupField 'root' 'unavailable' }

# The write and read each have their own outcome. Neither gates the other
# observations or the final startup marker.
$r13Health = [IO.Path]::Combine($r13Root, 'r13-startup-health.txt')
try {
    [IO.File]::WriteAllText($r13Health, 'r13-startup-health')
    R13StartupField 'journal_write' 'ok'
} catch { R13StartupField 'journal_write' 'failed' }
try {
    if ([IO.File]::ReadAllText($r13Health) -ceq 'r13-startup-health') {
        R13StartupField 'journal_read' 'ok'
    } else { R13StartupField 'journal_read' 'unexpected' }
} catch { R13StartupField 'journal_read' 'failed' }

try {
    Add-Type -Namespace AsfR13 -Name Modes -ErrorAction Stop -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("kernel32.dll")]
public static extern System.IntPtr GetStdHandle(int id);
[System.Runtime.InteropServices.DllImport("kernel32.dll")]
public static extern bool GetConsoleMode(System.IntPtr handle, out uint mode);
'@
} catch {}
foreach ($key in @('input_mode', 'output_mode')) {
    try {
        [uint32]$mode = 0
        $std = if ($key -eq 'input_mode') { -10 } else { -11 }
        if ([AsfR13.Modes]::GetConsoleMode([AsfR13.Modes]::GetStdHandle($std), [ref]$mode)) {
            R13StartupField $key $mode
        } else { R13StartupField $key 'unavailable' }
    } catch { R13StartupField $key 'unavailable' }
}
[Console]::WriteLine('__R13_STARTUP_' + 'END__')
