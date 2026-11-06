<#
.SYNOPSIS
  Cria um atalho "AutoClip Studio.lnk" com o ícone do aplicativo.

.DESCRIPTION
  O atalho abre a janela do AutoClip Studio (.venv\Scripts\pythonw.exe app.py, sem janela de console), com a pasta
  do projeto como pasta de trabalho e o ícone assets\autoclip.ico.
  Por padrão o atalho é criado na pasta do projeto. Nada é criado na Área de Trabalho nem no Menu Iniciar, a menos
  que você peça com -Desktop ou -StartMenu.

.PARAMETER Destination
  Pasta onde o atalho será criado (padrão: a pasta do projeto).

.PARAMETER Desktop
  Cria (também) o atalho na sua Área de Trabalho.

.PARAMETER StartMenu
  Cria (também) o atalho no Menu Iniciar (Programas).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File "C:\Faceless AI Meta\Editor de Video\tools\make_shortcut.ps1"
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File "C:\Faceless AI Meta\Editor de Video\tools\make_shortcut.ps1" -Desktop
#>
[CmdletBinding()]
param(
    [string]$Destination = "",
    [switch]$Desktop,
    [switch]$StartMenu
)
$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
$pythonw = Join-Path $root ".venv\Scripts\pythonw.exe"
$app = Join-Path $root "app.py"
$icon = Join-Path $root "assets\autoclip.ico"
foreach ($p in @($pythonw, $app, $icon)) {
    if (-not (Test-Path -LiteralPath $p)) { throw "Arquivo não encontrado: $p" }
}

$targets = @()
if ($Destination) { $targets += $Destination }
if ($Desktop) { $targets += [Environment]::GetFolderPath("Desktop") }
if ($StartMenu) { $targets += (Join-Path ([Environment]::GetFolderPath("StartMenu")) "Programs") }
if ($targets.Count -eq 0) { $targets += $root }

$shell = New-Object -ComObject WScript.Shell
foreach ($dir in $targets) {
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir | Out-Null }
    $lnk = Join-Path $dir "AutoClip Studio.lnk"
    $s = $shell.CreateShortcut($lnk)
    $s.TargetPath = $pythonw
    $s.Arguments = '"' + $app + '"'
    $s.WorkingDirectory = $root
    $s.IconLocation = "$icon,0"
    $s.Description = "AutoClip Studio — edição automática de vídeos"
    $s.WindowStyle = 1
    $s.Save()
    Write-Output "Atalho criado: $lnk"
}
