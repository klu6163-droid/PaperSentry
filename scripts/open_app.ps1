# PaperSentry 启动 Web UI 脚本
# 用法: .\scripts\open_app.ps1

$projectDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "PaperSentry Web UI" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan

# 切换到项目目录
Set-Location $projectDir

# 激活虚拟环境
$venvActivate = ".\.venv\Scripts\Activate.ps1"
if (Test-Path $venvActivate) {
    & $venvActivate
    Write-Host "[OK] 虚拟环境已激活" -ForegroundColor Green
} else {
    Write-Host "[WARN] 虚拟环境不存在: $venvActivate" -ForegroundColor Yellow
}

Write-Host "`n启动 Web UI..." -ForegroundColor Yellow
Write-Host "访问地址: http://localhost:8765" -ForegroundColor Green
Write-Host "按 Ctrl+C 停止服务`n" -ForegroundColor Gray

# 启动服务
python -m papersentry serve
