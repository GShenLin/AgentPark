[CmdletBinding()]
param(
    [string]$JavaHome = $env:JAVA_HOME,
    [string]$SdkRoot = $env:ANDROID_HOME,
    [string]$OutputDirectory = '',
    [switch]$Offline
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
if (!$JavaHome) { $JavaHome = Join-Path $env:ProgramFiles 'Java\jdk-17' }
if (!$SdkRoot) { $SdkRoot = Join-Path $env:LOCALAPPDATA 'Android\Sdk' }
if (!$OutputDirectory) { $OutputDirectory = Join-Path $root 'artifacts\android' }
$required = @(
    (Join-Path $JavaHome 'bin\java.exe'),
    (Join-Path $SdkRoot 'platforms\android-34\android.jar'),
    (Join-Path $SdkRoot 'build-tools\34.0.0\apksigner.bat'),
    (Join-Path $SdkRoot 'build-tools\34.0.0\aapt.exe')
)
foreach ($file in $required) {
    if (!(Test-Path -LiteralPath $file -PathType Leaf)) { throw "Required build tool not found: $file" }
}
$previousJava = $env:JAVA_HOME
$previousSdk = $env:ANDROID_HOME
$previousOptions = $env:JAVA_TOOL_OPTIONS
try {
    $env:JAVA_HOME = $JavaHome
    $env:ANDROID_HOME = $SdkRoot
    $env:JAVA_TOOL_OPTIONS = "$previousOptions -Dfile.encoding=UTF-8 -Duser.language=en -Duser.country=US".Trim()
    $arguments = @('-p', (Join-Path $root 'android'), '--console=plain', '--no-daemon',
        ':app:assembleDebug', ':app:policyTest', ':app:lintDebug')
    if ($Offline) { $arguments += '--offline' }
    & (Join-Path $root 'android\gradlew.bat') @arguments
    if ($LASTEXITCODE -ne 0) { throw "Android build failed: exit $LASTEXITCODE" }
    $apkDirectory = Join-Path $root 'android\app\build\outputs\apk\debug'
    $metadata = Get-Content -LiteralPath (Join-Path $apkDirectory 'output-metadata.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($metadata.elements.Count -ne 1) { throw 'Expected exactly one universal debug APK' }
    $element = $metadata.elements[0]
    $source = Join-Path $apkDirectory $element.outputFile
    $signature = & (Join-Path $SdkRoot 'build-tools\34.0.0\apksigner.bat') verify --verbose --print-certs $source
    if ($LASTEXITCODE -ne 0) { throw 'APK signature verification failed' }
    $certificates = @($signature | Select-String '^Signer #[0-9]+ certificate SHA-256 digest: ([a-f0-9]{64})$')
    if ($certificates.Count -ne 1) { throw 'Expected exactly one verified APK signing certificate' }
    $signer = $certificates[0].Matches[0].Groups[1].Value
    $package = & (Join-Path $SdkRoot 'build-tools\34.0.0\aapt.exe') dump badging $source
    if ($LASTEXITCODE -ne 0) { throw 'APK metadata verification failed' }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $apkArchive = [System.IO.Compression.ZipFile]::OpenRead($source)
    try {
        foreach ($requiredWebAsset in @('assets/webui/index.html', 'assets/webui/portal-sw.js')) {
            if ($null -eq $apkArchive.GetEntry($requiredWebAsset)) {
                throw "APK is missing required webui asset: $requiredWebAsset"
            }
        }
        $runtimeEntry = $apkArchive.GetEntry('assets/runtime-assets.zip')
        if ($null -eq $runtimeEntry) { throw 'APK is missing assets/runtime-assets.zip' }
        $runtimeStream = New-Object System.IO.MemoryStream
        try {
            $entryStream = $runtimeEntry.Open()
            try { $entryStream.CopyTo($runtimeStream) } finally { $entryStream.Dispose() }
            $runtimeStream.Position = 0
            $runtimeZip = New-Object System.IO.Compression.ZipArchive($runtimeStream, [System.IO.Compression.ZipArchiveMode]::Read, $false, [Text.UTF8Encoding]::new($false))
            try {
                foreach ($requiredAsset in @(
                    'nodes/agent_node.py',
                    'functions/system_tools.py',
                    '.agents/skills/UISplite/SKILL.md'
                )) {
                    if ($null -eq $runtimeZip.GetEntry($requiredAsset)) {
                        throw "APK runtime-assets.zip is missing required asset: $requiredAsset"
                    }
                }
                foreach ($privateAsset in @('deploy/peer-network/client-trust/AgentPark-Root-CA.crt', 'config/coordinator-pin.local.json')) {
                    if ($null -ne $runtimeZip.GetEntry($privateAsset)) { throw "Deployment-local asset in APK: $privateAsset" }
                }
            } finally { $runtimeZip.Dispose() }
        } finally { $runtimeStream.Dispose() }
        foreach ($reqEntry in @($apkArchive.Entries | Where-Object { $_.FullName -like 'assets/chaquopy/requirements-*.imy' })) {
            $reqStream = New-Object System.IO.MemoryStream
            try {
                $es = $reqEntry.Open()
                try { $es.CopyTo($reqStream) } finally { $es.Dispose() }
                $reqStream.Position = 0
                $reqZip = New-Object System.IO.Compression.ZipArchive($reqStream, [System.IO.Compression.ZipArchiveMode]::Read)
                try {
                    $strayOpt = @($reqZip.Entries | Where-Object { $_.FullName -like 'opt/lib/*.so' })
                    if ($strayOpt.Count -gt 0) {
                        throw "APK $($reqEntry.FullName) still contains unrelocated opt/lib/*.so: $($strayOpt.FullName -join ', ')"
                    }
                    if ($null -ne $reqZip.GetEntry('yaml/_yaml.cpython-312.so') -and $null -eq $reqZip.GetEntry('chaquopy/lib/libyaml.so')) {
                        throw "APK $($reqEntry.FullName) is missing chaquopy/lib/libyaml.so required by PyYAML"
                    }
                    if ($null -ne $reqZip.GetEntry('lxml/etree.cpython-312.so')) {
                        foreach ($needLib in @('chaquopy/lib/libxml2.so', 'chaquopy/lib/libxslt.so', 'chaquopy/lib/libexslt.so')) {
                            if ($null -eq $reqZip.GetEntry($needLib)) {
                                throw "APK $($reqEntry.FullName) is missing $needLib required by lxml"
                            }
                        }
                    }
                } finally { $reqZip.Dispose() }
            } finally { $reqStream.Dispose() }
        }
    } finally { $apkArchive.Dispose() }
    $channel = Join-Path $OutputDirectory "signers\$signer"
    New-Item -ItemType Directory -Path $channel -Force | Out-Null
    $name = "AgentPark-$($element.versionName)-debug.apk"
    $destination = Join-Path $channel $name
    Copy-Item -LiteralPath $source -Destination $destination -Force
    $hash = (Get-FileHash -LiteralPath $destination -Algorithm SHA256).Hash.ToLowerInvariant()
    $release = [ordered]@{
        applicationId = $metadata.applicationId
        versionCode = [int]$element.versionCode
        versionName = $element.versionName
        signerSha256 = $signer
        sha256 = $hash
        size = (Get-Item -LiteralPath $destination).Length
    }
    [IO.File]::WriteAllText((Join-Path $channel 'latest.json'), ($release | ConvertTo-Json), [Text.UTF8Encoding]::new($false))
    "$hash  $name" | Set-Content -LiteralPath "$destination.sha256" -Encoding UTF8
    $signature | Set-Content -LiteralPath (Join-Path $channel 'signature-verification.txt') -Encoding UTF8
    $package | Set-Content -LiteralPath (Join-Path $channel 'package-info.txt') -Encoding UTF8
    Write-Output "APK: $destination"
    Write-Output "SHA256: $hash"
    Write-Output 'Debug-signed test build; not a store release. See docs/android.md.'
} finally {
    $env:JAVA_HOME = $previousJava
    $env:ANDROID_HOME = $previousSdk
    $env:JAVA_TOOL_OPTIONS = $previousOptions
}
