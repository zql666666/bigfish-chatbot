# ===== fix_key.ps1 : 单行重写 authorized_keys，修复断行 =====
$ak = "$env:USERPROFILE\.ssh\authorized_keys"
$dir = Split-Path $ak
if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }

$key = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINd9eDPOJqPQizndnHczk+dre6W9zGfDjL2s0G/SmLto bigfish-deploy@111.170.14.40'

# Set-Content 默认写单行 + 末尾换行，正好是 authorized_keys 标准格式（兼容 PS 4.0）
Set-Content -Path $ak -Value $key -Encoding ASCII
Write-Host "authorized_keys 已重写为单行:"
Get-Content $ak

# 修复 Windows 严格权限（Program Files 或 System32 两种安装位置都找）
$fix = $null
$g1 = Get-ChildItem 'C:\Program Files\OpenSSH' -Recurse -Filter 'FixUserFilePermissions.ps1' -ErrorAction SilentlyContinue | Select-Object -First 1
$g2 = Get-ChildItem 'C:\Windows\System32\OpenSSH' -Recurse -Filter 'FixUserFilePermissions.ps1' -ErrorAction SilentlyContinue | Select-Object -First 1
$g3 = Get-ChildItem 'C:\Program Files\OpenSSH-Win64' -Recurse -Filter 'FixUserFilePermissions.ps1' -ErrorAction SilentlyContinue | Select-Object -First 1
if ($g1) { $fix = $g1 } elseif ($g2) { $fix = $g2 } elseif ($g3) { $fix = $g3 }
if ($fix) {
    Write-Host ("修复权限: " + $fix.FullName)
    & powershell -ExecutionPolicy Bypass -File $fix.FullName
} else {
    Write-Host "未找到 FixUserFilePermissions.ps1，跳过（权限应已正确）"
}

Write-Host "KEY_REWRITTEN_OK"
