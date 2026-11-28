# Restart bot service cleanly. Kill leftovers first, then start one instance.
$root = 'E:\YZP\YZP_work\PCQUICK\project\openRHA'
Get-CimInstance Win32_Process |
  Where-Object { $_.CommandLine -like '*bot.main*' -and $_.Name -like 'python*' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 4
$busy = (netstat -ano | Select-String ':9101.*LISTENING')
if ($busy) { Write-Output 'port still busy, wait 3s more'; Start-Sleep -Seconds 3 }
$env:TMP = Join-Path $root 'data\tmp_svc'; $env:TEMP = $env:TMP
New-Item -ItemType Directory -Force -Path $env:TMP | Out-Null
$p = Start-Process -FilePath (Join-Path $root '.venv\Scripts\python.exe') -ArgumentList '-m','bot.main','serve' -WorkingDirectory $root -WindowStyle Hidden -PassThru
Write-Output ("PID: " + $p.Id)
