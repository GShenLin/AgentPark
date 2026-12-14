# Start DoubaoWork with a loopback-only connection for conversation import.
# Never stop the user's App, change its profile, or extract login credentials.
$ErrorActionPreference = 'Stop'
if (Get-Process -Name DoubaoWork -ErrorAction SilentlyContinue) {
    throw 'DoubaoWork is still running. Save your work and quit the App before using this launcher. No process was stopped.'
}
if (Get-NetTCPConnection -LocalPort 9227 -State Listen -ErrorAction SilentlyContinue) {
    throw 'Port 9227 is already in use. No application was started.'
}
$doubaoWorkExecutable = Join-Path $env:LOCALAPPDATA 'DoubaoWork\Application\app\DoubaoWork.exe'
if (-not (Test-Path -LiteralPath $doubaoWorkExecutable -PathType Leaf)) {
    throw 'The supported DoubaoWork Windows installation was not found.'
}
# Interactive App requested by the user. Uses its existing profile unchanged.
Start-Process -FilePath $doubaoWorkExecutable -ArgumentList @('--remote-debugging-port=9227', '--remote-debugging-address=127.0.0.1') -WindowStyle Normal
