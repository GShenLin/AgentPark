# Start the installed native ChatGPT App with a loopback-only memory connection.
# Does not stop running App processes or change the App's profile/login data.
$ErrorActionPreference = 'Stop'
if (Get-Process -Name ChatGPT -ErrorAction SilentlyContinue) {
    throw 'ChatGPT is still running. Save your work and quit ChatGPT before running this launcher. No process was stopped.'
}
if (Get-NetTCPConnection -LocalPort 9226 -State Listen -ErrorAction SilentlyContinue) {
    throw 'Port 9226 is already in use. No application was started.'
}
$chatGptPackages = @(Get-AppxPackage -Name OpenAI.Codex)
if ($chatGptPackages.Count -ne 1) {
    throw 'Exactly one supported ChatGPT Windows App installation is required.'
}
$chatGptExecutable = Join-Path $chatGptPackages[0].InstallLocation 'app\ChatGPT.exe'
if (-not (Test-Path -LiteralPath $chatGptExecutable -PathType Leaf)) {
    throw 'The installed ChatGPT executable was not found.'
}
# This is the interactive App requested by the user, not a background helper.
Start-Process -FilePath $chatGptExecutable -ArgumentList @('--remote-debugging-port=9226', '--remote-debugging-address=127.0.0.1') -WindowStyle Normal
