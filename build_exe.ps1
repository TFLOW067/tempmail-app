$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

pyinstaller --noconfirm --clean --onefile --windowed `
  --name TempMail `
  --icon tempmail.ico `
  --add-data "index.html;." `
  desktop.py

Write-Host ""
Write-Host "Terminé : $PSScriptRoot\dist\TempMail.exe"
