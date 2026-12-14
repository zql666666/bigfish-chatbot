# diag_tunnel.ps1 - diagnose outbound tunnel feasibility (serveo)
# Run as Administrator: powershell -ExecutionPolicy Bypass -File .\diag_tunnel.ps1
# Paste the FULL output back to your assistant (text, not screenshot).
$ErrorActionPreference = 'Continue'
$out = 'C:\bigfish_tunnel_diag.txt'
function P($m){ Write-Host $m; try { Add-Content -Path $out -Value $m -Encoding ASCII } catch {} }

P '==================== TUNNEL DIAG ===================='
P ('time=' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' host=' + $env:COMPUTERNAME)

# 1) locate ssh
$ssh = $null
foreach ($p in @('C:\Program Files\OpenSSH\OpenSSH-Win64\ssh.exe','C:\Program Files\OpenSSH\ssh.exe','C:\Windows\System32\OpenSSH\ssh.exe')) {
  if (Test-Path $p) { $ssh = $p; break }
}
P ('ssh client: ' + $ssh)
if (-not $ssh) { P 'NO_SSH'; exit 1 }

# 2) plain TCP connectivity test to relay hosts (no TLS yet)
P '--- TCP connect test (port 443) ---'
foreach ($h in @('serveo.net','a.pinggy.io','github.com','ntfy.sh')) {
  try {
    $tcp = New-Object System.Net.Sockets.TcpClient
    $ar = $tcp.BeginConnect($h, 443, $null, $null)
    $ok = $ar.AsyncWaitHandle.WaitOne(8000)
    if ($ok -and $tcp.Connected) { P ('TCP_OK   ' + $h + ':443') } else { P ('TCP_FAIL ' + $h + ':443 (timeout)') }
    $tcp.Close()
  } catch { P ('TCP_ERR  ' + $h + ':443 ' + $_.Exception.Message) }
}

# 3) TLS handshake test via .NET (tells us if SChannel can do TLS to relay)
P '--- TLS handshake test (SChannel) ---'
foreach ($h in @('serveo.net','ntfy.sh')) {
  try {
    $req = [System.Net.HttpWebRequest]::Create('https://' + $h + '/')
    $req.Timeout = 8000
    $req.Method = 'GET'
    $resp = $req.GetResponse()
    P ('TLS_OK   ' + $h + ' -> ' + $resp.StatusCode)
    $resp.Close()
  } catch { P ('TLS_FAIL ' + $h + ' ' + $_.Exception.Message) }
}

# 4) actual ssh serveo attempt with verbose, capture everything
P '--- ssh -v serveo attempt (port 443, up to 45s) ---'
$work = 'C:\bigfish_bridge'
if (-not (Test-Path $work)) { New-Item -ItemType Directory -Path $work -Force | Out-Null }
$outF = Join-Path $work 'diag_out.txt'
$errF = Join-Path $work 'diag_err.txt'
foreach ($f in @($outF,$errF)) { if (Test-Path $f) { Remove-Item $f -Force } }
$argStr = '-v -N -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=NUL -o ServerAliveInterval=15 -o ExitOnForwardFailure=no -p 443 -R 0:localhost:22 serveo.net'
P ('CMD: ssh ' + $argStr)
$proc = Start-Process -FilePath $ssh -ArgumentList $argStr -RedirectStandardOutput $outF -RedirectStandardError $errF -WindowStyle Hidden -PassThru
$ep = $null
for ($i = 0; $i -lt 45; $i++) {
  Start-Sleep -Seconds 1
  if ($proc.HasExited) { break }
  $txt = ''
  try { if (Test-Path $errF) { $txt = [System.IO.File]::ReadAllText($errF) } } catch {}
  try { if (Test-Path $outF) { $txt = $txt + [System.IO.File]::ReadAllText($outF) } } catch {}
  if ($txt -match 'serveousercontent\.com:(\d+)') { $ep = $Matches[1]; break }
  if ($txt -match 'Allocated port (\d+)') { $ep = $Matches[1]; break }
}
if ($ep) {
  P ''
  P '========================================================'
  P ('TUNNEL UP -> ENDPOINT=serveousercontent.com:' + $ep)
  P '========================================================'
} else {
  P 'TUNNEL FAILED - dumping captured ssh output:'
  P '----- STDERR -----'
  try { [System.IO.File]::ReadAllText($errF) -split "`r?`n" | ForEach-Object { P $_ } } catch { P '(cannot read errF)' }
  P '----- STDOUT -----'
  try { [System.IO.File]::ReadAllText($outF) -split "`r?`n" | ForEach-Object { P $_ } } catch { P '(cannot read outF)' }
  $ex = ''
  try { if ($proc.HasExited) { $ex = ' exitcode=' + $proc.ExitCode } } catch {}
  P ('PROC_STATE exited=' + $proc.HasExited + $ex)
}
P '==================== END DIAG ===================='
