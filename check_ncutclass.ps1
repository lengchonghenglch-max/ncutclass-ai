param()

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

Write-Host "[check] Python"
python --version

Write-Host "[check] Packages"
python -c "import dashscope, dotenv, requests, playwright, yaml, websocket, PIL, numpy; print('imports_ok')"

Write-Host "[check] ffmpeg"
ffmpeg -version | Select-Object -First 1

Write-Host "[check] Script compile"
python -m py_compile scripts\extract_ncut_classroom.py
python -m py_compile scripts\transcribe_dashscope.py
python -m py_compile scripts\transcribe_ncut_video.py
python -m py_compile scripts\collect_ncut_course_videos.py
python -m py_compile scripts\extract_ppt_outline.py
python -m py_compile scripts\validate_final_note.py
python -m py_compile scripts\review_final_note.py

Write-Host "[check] Required files"
$required = @(
    ".env",
    "requirements.txt",
    "run_ncut_pipeline.ps1",
    "run_ncut_pipeline.cmd",
    "scripts\\extract_ncut_classroom.py",
    "scripts\\transcribe_dashscope.py",
    "scripts\\transcribe_ncut_video.py",
    "scripts\\collect_ncut_course_videos.py",
    "scripts\\extract_ppt_outline.py",
    "scripts\\validate_final_note.py",
    "scripts\\review_final_note.py"
)
foreach ($path in $required) {
    if (-not (Test-Path (Join-Path $root $path))) {
        throw "Missing required file: $path"
    }
}

Write-Host "[check] Entry help"
python scripts\extract_ncut_classroom.py --help | Out-Null
python scripts\transcribe_dashscope.py --help | Out-Null
python scripts\validate_final_note.py --help | Out-Null

Write-Host "[check] OK"
exit 0
