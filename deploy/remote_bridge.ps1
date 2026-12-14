# remote_bridge.ps1 - outbound reverse SSH tunnel via Pinggy to expose the VM's port 22
# Run as Administrator:
#   powershell -ExecutionPolicy Bypass -File .\remote_bridge.ps1
# Keep this window OPEN. It auto-reconnects before the 60-min expiry and re-reports the endpoint.
#
# WHY: public 111.170.14.40:22 is a shared NAT gateway (Linux), NOT this Windows VM.
#      So the VM tunnels OUT to Pinggy; we then reach the VM's own sshd through that tunnel.
#
# TOKEN: the script launches EVERY candidate below at once to defeat 1/i/l and V/Y/u/d
#        OCR ambiguity. Only the variant matching your Pinggy account (10001@qq.com)
#        will appear in the dashboard (Active Tunnels). Copy THAT tunnel's tcp:// address.
$ErrorActionPreference = 'Continue'

$work      = 'C:\bigfish_bridge'
$keyFile   = Join-Path $work 'id_ed25519_bridge'
$Log       = Join-Path $work 'bridge.log'
$EpFile    = Join-Path $work 'endpoint.txt'
$Topic     = 'bigfish-tun-7x9k2q'   # ntfy topic (best-effort report)

if (-not (Test-Path $work)) { New-Item -ItemType Directory -Path $work -Force | Out-Null }

function Log($m) {
  $line = ('{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $m)
  try { Add-Content -Path $Log -Value $line -Encoding ASCII } catch {}
  Write-Host $line
}

function ReadFileSafe($p) {
  for ($k = 0; $k -lt 8; $k++) {
    try {
      $fs = [System.IO.File]::Open($p, 'Open', [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
      try {
        $b = New-Object byte[] $fs.Length
        $n = $fs.Read($b, 0, $fs.Length)
        return [System.Text.Encoding]::ASCII.GetString($b, 0, $n)
      } finally { $fs.Close() }
    } catch { Start-Sleep -Milliseconds 200 }
  }
  return ''
}

# Read both stdout and stderr capture files (ssh prints the allocation line to stderr)
function ReadMerge($outF, $errF) {
  $a = ReadFileSafe $outF
  $b = ReadFileSafe $errF
  if ($a -and $b) { return ($a + "`n" + $b) }
  if ($b) { return $b }
  return $a
}

# Report via best-effort HTTP channels (user copy of the console line is the reliable path)
function Report($msg) {
  $done = $false
  # 1) curl.exe (Win10+)
  try { if (Get-Command curl.exe -ErrorAction SilentlyContinue) { curl.exe -s --max-time 12 -d $msg https://ntfy.sh/$Topic 2>$null | Out-Null; $done = $true } } catch {}
  # 2) WebClient (last resort)
  if (-not $done) {
    try {
      $wc = New-Object System.Net.WebClient
      $wc.Headers.Add('Content-Type','text/plain')
      $wc.UploadString(('https://ntfy.sh/' + $Topic), 'POST', $msg) | Out-Null
      $done = $true
    } catch {}
  }
}

# locate ssh client
$ssh = $null
foreach ($p in @('C:\Program Files\OpenSSH\OpenSSH-Win64\ssh.exe','C:\Program Files\OpenSSH\ssh.exe','C:\Windows\System32\OpenSSH\ssh.exe')) {
  if (Test-Path $p) { $ssh = $p; break }
}
if (-not $ssh) { Log 'NO_SSH_CLIENT_FOUND'; exit 1 }
Log ('ssh client: ' + $ssh)
$keygen = Join-Path (Split-Path -Parent $ssh) 'ssh-keygen.exe'
if (-not (Test-Path $keygen)) { Log ('WARN keygen not found at ' + $keygen) }

# ensure local sshd running (we will connect TO it through the tunnel)
$svc = Get-Service sshd -ErrorAction SilentlyContinue
if ($svc -and $svc.Status -ne 'Running') { try { Start-Service sshd } catch {} }
$svc = Get-Service sshd -ErrorAction SilentlyContinue
if ($svc) { Log ('sshd status: ' + $svc.Status) } else { Log 'sshd service NOT FOUND - the VM cannot accept the tunnel' }

# generate bridge key if missing
if (-not (Test-Path $keyFile)) {
  if (Test-Path $keygen) {
    $gen = Start-Process -FilePath $keygen -ArgumentList ('-t ed25519 -f "' + $keyFile + '" -N "" -q') -WindowStyle Hidden -Wait -PassThru
    Log ('generated bridge key: ' + $keyFile + ' rc=' + $gen.ExitCode)
  } else {
    Log 'KEYGEN_MISSING - cannot generate bridge key'
  }
} else {
  Log ('bridge key exists: ' + $keyFile)
}

# clean previous pinggy ssh
Get-WmiObject Win32_Process -Filter "Name='ssh.exe'" | Where-Object { $_.CommandLine -match 'pinggy' } | ForEach-Object {
  try { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue } catch {}
}

Log ('BRIDGE_START host=' + $env:COMPUTERNAME)

# ---------------------------------------------------------------------------
# Defeat 1/i/l and V/Y/u/d OCR ambiguity: launch ALL likely token variants at
# once. Only the variant whose token matches your Pinggy account will appear in
# the dashboard (https://dashboard.pinggy.io -> Active Tunnels). Copy THAT
# tunnel's tcp:// address and send it here. The "VARIANT # (token) ALLOCATED"
# log line tells you which one it was.
# ---------------------------------------------------------------------------
$candidates = @(
  'ZNiPu1YdYdu',   # user copy-paste (lowercase i)
  'ZN1Pu1YdYdu',   # vision-read (digit 1)
  'ZNiPuIYdVu',    # token seen in the one working session's log
  'ZN1PuIYdVu'
)

while ($true) {
  $procs = @()
  $variant = 0
  foreach ($tok in $candidates) {
    $variant++
    $outF = Join-Path $work ('v' + $variant + '.out.txt')
    $errF = Join-Path $work ('v' + $variant + '.err.txt')
    if (Test-Path $outF) { Remove-Item $outF -Force -ErrorAction SilentlyContinue }
    if (Test-Path $errF) { Remove-Item $errF -Force -ErrorAction SilentlyContinue }
    $target = ($tok + '+tcp@pro.pinggy.io')
    $argStr = ('-i "{0}" -N -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=NUL -o ServerAliveInterval=20 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=no -p 443 -R 0:localhost:22 ' + $target) -f $keyFile
    $p = Start-Process -FilePath $ssh -ArgumentList $argStr -RedirectStandardOutput $outF -RedirectStandardError $errF -WindowStyle Hidden -PassThru
    Log ('VARIANT ' + $variant + ' token=' + $tok + ' pid=' + $p.Id)
    $procs += ,@{variant=$variant; token=$tok; proc=$p; outF=$outF; errF=$errF}
  }

  # give pinggy a moment to allocate ports
  Start-Sleep -Seconds 15
  foreach ($pr in $procs) {
    $txt = ReadMerge $pr.outF $pr.errF
    if ($txt -match 'Allocated port ([0-9]+)') {
      Log ('VARIANT ' + $pr.variant + ' (' + $pr.token + ') ALLOCATED port ' + $Matches[1])
    } else {
      $raw = (ReadMerge $pr.outF $pr.errF) -split "`r?`n" | Where-Object { $_.Trim() } | Select-Object -First 2
      Log ('VARIANT ' + $pr.variant + ' (' + $pr.token + ') no allocation. raw: ' + ($raw -join ' | '))
    }
  }

  Write-Host ''
  Write-Host '========================================================'
  Write-Host ' ALL TOKEN VARIANTS ARE LAUNCHED. Now open the Pinggy'
  Write-Host ' dashboard:  https://dashboard.pinggy.io  ->  Active Tunnels'
  Write-Host ' Only the variant matching your account will show up there.'
  Write-Host ' Copy THAT tunnel''s  tcp://<sub>.<region>.pinggy.link:<port>'
  Write-Host ' and paste it back here. (The log shows which VARIANT# it was.)'
  Write-Host '========================================================'
  Write-Host ''

  # hold until all dead or ~55 min (free tunnel expires at 60 min)
  $deadline = (Get-Date).AddMinutes(55)
  while ((Get-Date) -lt $deadline) {
    $alive = @($procs | Where-Object { -not $_.proc.HasExited })
    if ($alive.Count -eq 0) { break }
    Start-Sleep -Seconds 10
  }
  foreach ($pr in $procs) { try { if (-not $pr.proc.HasExited) { Stop-Process -Id $pr.proc.Id -Force -ErrorAction SilentlyContinue } } catch {} }
  Log 'ALL_DOWN recycling in 5s'
  Start-Sleep -Seconds 5
}
