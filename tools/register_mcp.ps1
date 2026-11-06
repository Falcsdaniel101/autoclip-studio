<#
.SYNOPSIS
  Registra o servidor MCP do AutoClip Studio no Claude Code (CLI oficial "claude mcp").

.DESCRIPTION
  1. Verifica o Python do .venv e o mcp_server.py ("mcp_server.py --check", não altera nada).
  2. Remove um registro anterior com o mesmo nome (se existir).
  3. Executa: claude mcp add --scope <escopo> <nome> -e PYTHONUTF8=1 -- "<python do .venv>" "<mcp_server.py>"
  4. Mostra o resultado com: claude mcp get <nome>

.PARAMETER Scope
  user (padrão: disponível em todos os projetos), local (só este projeto, só para você) ou project (.mcp.json
  na pasta do AutoClip Studio).

.PARAMETER Name
  Nome do servidor no Claude Code (padrão: autoclip-studio).

.PARAMETER SkipCheck
  Pula a verificação da instalação.

.PARAMETER ClaudeExe
  Caminho do executável do Claude Code (padrão: o comando "claude" encontrado no PATH).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File "C:\Faceless AI Meta\Editor de Video\tools\register_mcp.ps1"
#>
[CmdletBinding()]
param(
    [ValidateSet("user", "local", "project")]
    [string]$Scope = "user",
    [ValidatePattern('^[A-Za-z0-9_-]{1,64}$')]
    [string]$Name = "autoclip-studio",
    [switch]$SkipCheck,
    [string]$ClaudeExe = ""
)

function Fail([string]$Message) {
    Write-Host "ERRO: $Message" -ForegroundColor Red
    exit 1
}

$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"
$server = Join-Path $root "mcp_server.py"

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    Fail "Python do ambiente virtual não encontrado em `"$python`". Crie o .venv do AutoClip Studio primeiro."
}
if (-not (Test-Path -LiteralPath $server -PathType Leaf)) {
    Fail "mcp_server.py não encontrado em `"$server`"."
}
if ($ClaudeExe) {
    if (-not (Test-Path -LiteralPath $ClaudeExe -PathType Leaf)) { Fail "Claude Code não encontrado em `"$ClaudeExe`"." }
    $claude = (Resolve-Path -LiteralPath $ClaudeExe).Path
} else {
    $claude = Get-Command claude -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $claude) {
        Fail "Comando 'claude' não encontrado no PATH. Instale o Claude Code e abra um novo terminal."
    }
}

if (-not $SkipCheck) {
    Write-Host "Verificando a instalação do AutoClip Studio..."
    & $python $server --check
    if ($LASTEXITCODE -ne 0) { Fail "A verificação falhou (veja a mensagem acima)." }
}

# "project" grava o .mcp.json na pasta atual: usa sempre a pasta do AutoClip Studio.
Push-Location -LiteralPath $root
try {
    Write-Host "Removendo registro anterior de '$Name' no escopo '$Scope' (se existir)..."
    & $claude mcp remove $Name --scope $Scope 2>&1 | Out-Null

    Write-Host "Registrando '$Name' no escopo '$Scope'..."
    # '--' entre aspas: sem elas o PowerShell engole o separador ao chamar um claude.ps1 (instalação via npm)
    # e o -e (que aceita vários valores) passaria a consumir o caminho do Python.
    $global:LASTEXITCODE = 0
    & $claude mcp add --scope $Scope $Name -e PYTHONUTF8=1 '--' $python $server
    if ($LASTEXITCODE -ne 0) { Fail "'claude mcp add' falhou (código $LASTEXITCODE)." }

    Write-Host ""
    $global:LASTEXITCODE = 0
    & $claude mcp get $Name
    if ($LASTEXITCODE -ne 0) { Fail "'claude mcp get $Name' falhou; confira com 'claude mcp list'." }
} finally {
    Pop-Location
}

Write-Host ""
Write-Host "Pronto. Reinicie o Claude Code (feche e abra a sessão) e digite /mcp para ver o '$Name' conectado." -ForegroundColor Green
