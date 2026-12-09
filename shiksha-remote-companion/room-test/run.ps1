# Run the room harness on Windows against a native livekit-server.exe.
#
#   .\room-test\run.ps1 -Server C:\tools\livekit-server.exe
#
# Without -Server it assumes a server is already running at $env:LIVEKIT_URL
# (default ws://127.0.0.1:7880, key "devkey", secret "secret").
# Exit code is the harness's: 0 all checks passed, 1 a check failed, 2 could not join.
param([string]$Server = "")

$env:LIVEKIT_URL = if ($env:LIVEKIT_URL) { $env:LIVEKIT_URL } else { "ws://127.0.0.1:7880" }
$env:LIVEKIT_API_KEY = if ($env:LIVEKIT_API_KEY) { $env:LIVEKIT_API_KEY } else { "devkey" }
$env:LIVEKIT_API_SECRET = if ($env:LIVEKIT_API_SECRET) { $env:LIVEKIT_API_SECRET } else { "secret" }
$env:Path += ";$env:USERPROFILE\.cargo\bin"

$proc = $null
if ($Server) {
    if (-not (Test-Path $Server)) { Write-Error "no such file: $Server"; exit 3 }
    $proc = Start-Process -FilePath $Server -ArgumentList "--dev", "--node-ip", "127.0.0.1" -PassThru -WindowStyle Hidden
    Start-Sleep -Seconds 3
}
try {
    Set-Location (Join-Path $PSScriptRoot "..")
    cargo run -p shiksha-companion-livekit --features testkit --example room_harness
    $code = $LASTEXITCODE
} finally {
    if ($proc -and -not $proc.HasExited) { Stop-Process -Id $proc.Id -Force }
}
exit $code
