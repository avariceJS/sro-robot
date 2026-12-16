# Disposable Windows runner only. Neither install may start the Office client.
param([string]$Package, [string]$AppRoot, [string]$Version, [string]$Thumbprint)
$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted') {
    throw 'The installation smoke test requires a disposable GitHub runner'
}
$dir = Join-Path $env:LOCALAPPDATA 'Programs\SroKad'
$app = Join-Path $dir 'SroKad.exe'
$flag = Join-Path $env:LOCALAPPDATA 'SroKad-Updates\installing.flag'
$scheme = 'HKCU:\Software\Classes\srokad'
$uninstall = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\SroOfficeKad_is1'
$links = foreach ($folder in 'DesktopDirectory', 'Programs') {
    Join-Path ([Environment]::GetFolderPath($folder)) 'СРО Офис — КАД.lnk'
}
foreach ($item in ($links + @($dir, $scheme, $uninstall, $flag))) {
    if (Test-Path -LiteralPath $item) { throw 'Expected a clean Windows profile' }
}
function Invoke-Installer([string]$File, [string[]]$Options, [int]$Expected = 0) {
    $result = Start-Process -FilePath $File -ArgumentList $Options -PassThru -Wait
    if ($result.ExitCode -ne $Expected) { throw "Installer exit code $($result.ExitCode), expected $Expected" }
    if (Test-Path -LiteralPath $flag) { throw 'Installer did not release its flag' }
    if (Get-Process SroKad -ErrorAction SilentlyContinue) { throw 'Silent install launched Office' }
}
$quiet = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART')
$options = $quiet + @('/NOCLOSEAPPLICATIONS', '/NORESTARTAPPLICATIONS')
$previous = 'out\previous\SroKadSetup-0.0.1.exe'
Invoke-Installer $previous $options
if ((Get-ItemPropertyValue $uninstall DisplayVersion) -cne '0.0.1') { throw 'Wrong initial version' }

# The pre-install check must decline a busy app (Inno exit code 7) before replacing any payload.
$original = (Get-FileHash $app).Hash
$busy = [IO.File]::Open($app, 'Open', 'Read', 'None')
try {
    $elapsed = [Diagnostics.Stopwatch]::StartNew()
    Invoke-Installer $Package $options 7
    if ($elapsed.Elapsed.TotalSeconds -lt 9) { throw 'No wait for the busy executable' }
} finally { $busy.Dispose() }
if ((Get-FileHash $app).Hash -ne $original -or
    (Get-ItemPropertyValue $uninstall DisplayVersion) -cne '0.0.1') { throw 'Changed busy installation' }

$shell = New-Object -ComObject Shell.Application
foreach ($pass in 1, 2) {
    Invoke-Installer $Package $options
    if ((Get-ItemPropertyValue $uninstall DisplayVersion) -cne $Version) { throw 'Wrong version' }
    foreach ($relative in 'SroKad.exe', 'resources\app.asar') {
        if ((Get-FileHash "$dir\$relative").Hash -ne (Get-FileHash "$AppRoot\$relative").Hash) {
            throw "Incorrect installed file $relative"
        }
    }
    foreach ($link in $links) {
        if (!(Test-Path -LiteralPath $link -PathType Leaf)) { throw "Missing user shortcut: $link" }
        # Inspect the existing Unicode shell item without creating a WSH shortcut.
        $folder = $shell.NameSpace([IO.Path]::GetDirectoryName($link))
        $item = $folder.ParseName([IO.Path]::GetFileName($link))
        $target = $item.GetLink.Path
        if (!$item.IsLink -or $target -ne $app) {
            throw "Incorrect shortcut: $link points to '$target', expected '$app'"
        }
    }
    if ((Get-Item $scheme).GetValue('URL Protocol') -cne '' -or
        (Get-Item "$scheme\shell\open\command").GetValue('') -ne ('"' + $app + '"')) {
        throw 'Invalid activation registration'
    }
}
# A second launch during replacement must exit before opening any Office window.
$null = New-Item -ItemType File -Path $flag
try {
    $probe = Start-Process -FilePath $app -PassThru
    if (!$probe.WaitForExit(10000) -or $probe.ExitCode -ne 0) { throw 'Activation during update' }
} finally { Remove-Item -LiteralPath $flag }
Invoke-Installer $previous $options 7
if ((Get-ItemPropertyValue $uninstall DisplayVersion) -cne $Version) { throw 'Allowed downgrade' }
$remove = Join-Path $dir 'unins000.exe'
if ((Get-AuthenticodeSignature $remove).SignerCertificate.Thumbprint -ne $Thumbprint) {
    throw 'Wrong uninstaller identity'
}
Invoke-Installer $remove $quiet
foreach ($item in ($links + @($app, $scheme, $uninstall))) {
    if (Test-Path -LiteralPath $item) { throw 'Uninstall left the app or a registration behind' }
}
Write-Output 'Verified per-user install, busy app, upgrade, shortcuts, activation, reinstall, downgrade rejection and uninstall'
