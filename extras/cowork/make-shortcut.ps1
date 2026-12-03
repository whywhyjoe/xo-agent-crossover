# Create a Windows .lnk shortcut. A shortcut is a COM object and there is
# no stdlib way to write one, so this script is the shim.
#
# It exists as a FILE, invoked as
#   powershell.exe -NoProfile -ExecutionPolicy Bypass -File make-shortcut.ps1
#     -LinkPath <lnk> -Target <exe> -Arguments <args> -WorkingDirectory <dir>
# precisely so no caller has to compose a -Command string with paths
# interpolated into it. Argv quoting is the OS's job; apostrophes, spaces
# and `$` in any of these values are inert here.

param(
  [Parameter(Mandatory = $true)][string]$LinkPath,
  [Parameter(Mandatory = $true)][string]$Target,
  [string]$Arguments = '',
  [string]$WorkingDirectory = ''
)

$ErrorActionPreference = 'Stop'

$parent = Split-Path -Path $LinkPath -Parent
if ($parent -and -not (Test-Path -LiteralPath $parent)) {
  New-Item -ItemType Directory -Force -Path $parent | Out-Null
}

$shell = New-Object -ComObject WScript.Shell
$link = $shell.CreateShortcut($LinkPath)
$link.TargetPath = $Target
$link.Arguments = $Arguments
if ($WorkingDirectory) { $link.WorkingDirectory = $WorkingDirectory }
$link.Save()

if (-not (Test-Path -LiteralPath $LinkPath)) {
  Write-Error "shortcut not written: $LinkPath"
  exit 1
}
exit 0
