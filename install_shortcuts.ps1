$ErrorActionPreference = 'Stop'

$root = $PSScriptRoot
$exe  = Join-Path $root 'dist\TempMail.exe'
$ico  = Join-Path $root 'tempmail.ico'

if (-not (Test-Path $exe)) {
    throw "EXE introuvable : $exe"
}

$desktop = [Environment]::GetFolderPath('Desktop')
$start   = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'

$shell = New-Object -ComObject WScript.Shell
$targets = @($desktop, $start)

foreach ($folder in $targets) {
    if (-not (Test-Path $folder)) { New-Item -ItemType Directory -Path $folder -Force | Out-Null }
    $link = Join-Path $folder 'TempMail.lnk'
    $shortcut = $shell.CreateShortcut($link)
    $shortcut.TargetPath = $exe
    $shortcut.WorkingDirectory = Split-Path $exe
    $shortcut.IconLocation = "$ico,0"
    $shortcut.Description = 'TempMail - application Windows'
    $shortcut.Save()
    Write-Host "Raccourci créé : $link"
}
