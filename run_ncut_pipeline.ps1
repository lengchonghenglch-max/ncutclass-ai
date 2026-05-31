param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string]$Source,

    [Parameter(Position = 1)]
    [string]$OutputDir = "test_out",

    [switch]$SyncVault,

    [string]$VaultDir = ""
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

Write-Host "[1/3] Extracting NCUT replay metadata..."
python scripts\extract_ncut_classroom.py $Source --output-dir $OutputDir --browser-runtime-auth --export-markdown-note --markdown-note-mode final-explained
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[2/3] Running DashScope transcription and summary..."
$args = @("scripts\transcribe_dashscope.py", (Join-Path $OutputDir "metadata.json"), "--output-dir", $OutputDir)
if ($SyncVault) {
    if (-not $VaultDir) {
        $VaultDir = Join-Path $root "vault"
    }
    $args += @("--vault-dir", $VaultDir, "--init-vault")
}
python @args
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[3/3] Validating lesson note..."
python scripts\validate_final_note.py (Join-Path $OutputDir "lesson_note.md") --json
exit $LASTEXITCODE
