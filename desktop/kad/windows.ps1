# Run from desktop/kad on Windows x64 after package.mjs.
param([switch]$Release)
$ErrorActionPreference = 'Stop'
$metadata = Get-Content out/app/package.json -Raw | ConvertFrom-Json
if ($metadata.office -cne 'https://sro-office.ru' -or $metadata.version -notmatch '^\d+\.\d+\.\d+$') {
    throw 'Expected a production desktop build'
}
$version = "$($metadata.version).0"
$base = 'https://sro-office.ru/kad-desktop'
$sdk = Get-ChildItem "${env:ProgramFiles(x86)}\Windows Kits\10\bin\10.*\x64\makeappx.exe" |
    Sort-Object { [version]$_.Directory.Parent.Name } -Descending | Select-Object -First 1
if (!$sdk) { throw 'Windows SDK required' }
$certificate = $null
if ($Release) {
    if (!$env:KAD_PFX_BASE64 -or !$env:KAD_PFX_PASSWORD -or !$env:KAD_PUBLISHER) {
        throw 'Missing desktop signing identity'
    }
    $pfx = Join-Path $env:RUNNER_TEMP 'kad-signing.pfx'
    try {
        [IO.File]::WriteAllBytes($pfx, [Convert]::FromBase64String($env:KAD_PFX_BASE64))
        $password = ConvertTo-SecureString $env:KAD_PFX_PASSWORD -AsPlainText -Force
        $certificate = Import-PfxCertificate -FilePath $pfx -Password $password -CertStoreLocation Cert:\CurrentUser\My |
            Where-Object HasPrivateKey
    } finally {
        Remove-Item -LiteralPath $pfx -ErrorAction SilentlyContinue
        Remove-Item Env:KAD_PFX_BASE64, Env:KAD_PFX_PASSWORD
    }
} else {
    $certificate = New-SelfSignedCertificate -Type CodeSigningCert -Subject 'CN=SRO KAD CI Only' -CertStoreLocation Cert:\CurrentUser\My
}
if (@($certificate).Count -ne 1 -or !$certificate) { throw 'One signing certificate required' }
try {
    if ($Release -and $certificate.Subject -cne $env:KAD_PUBLISHER) { throw 'Publisher mismatch' }
    $publisher = [Security.SecurityElement]::Escape($certificate.Subject)
    $root = 'out/bin/SRO KAD-win32-x64'
    if (!(Test-Path "$root/SroKad.exe")) { throw 'Missing packaged Windows application' }
    $null = New-Item -Type Directory -Force -Path "$root/Assets", 'out/feed'
    Add-Type -AssemblyName System.Drawing
    $icon = [Drawing.Image]::FromFile((Resolve-Path 'out/app/icon.png'))
    foreach ($size in 44, 50, 150) {
        $bitmap = [Drawing.Bitmap]::new($icon, $size, $size)
        $bitmap.Save((Join-Path $PWD "$root/Assets/$size.png"), [Drawing.Imaging.ImageFormat]::Png)
        $bitmap.Dispose()
    }
    $icon.Dispose()
    @"
<Package xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10"
 xmlns:uap="http://schemas.microsoft.com/appx/manifest/uap/windows10"
 xmlns:rescap="http://schemas.microsoft.com/appx/manifest/foundation/windows10/restrictedcapabilities"
 IgnorableNamespaces="uap rescap">
 <Identity Name="SROOffice.Kad" Publisher="$publisher" Version="$version" ProcessorArchitecture="x64" />
 <Properties><DisplayName>СРО Офис — КАД</DisplayName><PublisherDisplayName>СРО Офис</PublisherDisplayName><Logo>Assets\50.png</Logo></Properties>
 <Resources><Resource Language="ru-RU" /></Resources>
 <Dependencies><TargetDeviceFamily Name="Windows.Desktop" MinVersion="10.0.19041.0" MaxVersionTested="10.0.26100.0"/></Dependencies>
 <Applications>
  <Application Id="Kad" Executable="SroKad.exe" EntryPoint="Windows.FullTrustApplication">
   <uap:VisualElements DisplayName="СРО Офис — КАД" Description="Поиск судебных актов" BackgroundColor="transparent"
     Square44x44Logo="Assets\44.png" Square150x150Logo="Assets\150.png"/>
   <Extensions><uap:Extension Category="windows.protocol"><uap:Protocol Name="srokad"/></uap:Extension></Extensions>
  </Application>
 </Applications>
 <Capabilities><rescap:Capability Name="runFullTrust" /></Capabilities>
</Package>
"@ | Set-Content "$root/AppxManifest.xml" -Encoding utf8
    $file = "SroKad-$version.msix"
    $package = "out/feed/$file"
    & $sdk.FullName pack /d $root /p $package /o
    if ($LASTEXITCODE) { throw 'MSIX build failed' }
    $signTool = Join-Path $sdk.DirectoryName 'signtool.exe'
    $stamp = @()
    if ($Release) { $stamp = @('/tr', 'http://timestamp.digicert.com', '/td', 'SHA256') }
    & $signTool sign /sha1 $certificate.Thumbprint /fd SHA256 @stamp $package
    if ($LASTEXITCODE) { throw 'MSIX signing failed' }
    if ($Release) {
        & $signTool verify /pa $package
        if ($LASTEXITCODE) { throw 'MSIX verification failed' }
    }
    $descriptor = @"
<AppInstaller xmlns="http://schemas.microsoft.com/appx/appinstaller/2018" Version="$version" Uri="$base/SroKad.appinstaller">
 <MainPackage Name="SROOffice.Kad" Publisher="$publisher" Version="$version" ProcessorArchitecture="x64" Uri="$base/$file"/>
 <UpdateSettings><OnLaunch HoursBetweenUpdateChecks="0"/><AutomaticBackgroundTask/></UpdateSettings>
</AppInstaller>
"@
    $candidate = 'out/SroKad.appinstaller'
    $descriptor | Set-Content $candidate -Encoding utf8
    python check_msix.py $root $package $candidate
    if ($LASTEXITCODE) { throw 'MSIX read-back failed' }
    if ($Release) { Move-Item $candidate 'out/feed/SroKad.appinstaller' -Force }
    else { Remove-Item $candidate }
    Get-FileHash $package -Algorithm SHA256
} finally {
    Remove-Item -LiteralPath "Cert:\CurrentUser\My\$($certificate.Thumbprint)" -DeleteKey
}
