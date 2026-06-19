# PaperSentry 每日任务脚本
# 用法: .\scripts\run_daily.ps1

$ErrorActionPreference = "Continue"
$projectDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "PaperSentry 每日任务" -ForegroundColor Cyan
Write-Host "时间: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')" -ForegroundColor Cyan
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

# 刷新 RSS
Write-Host "`n[1/3] 刷新 RSS 源..." -ForegroundColor Yellow
python -m papersentry refresh
if ($LASTEXITCODE -ne 0) {
    Write-Host "[WARN] RSS 刷新有错误，继续执行..." -ForegroundColor Yellow
}

# 重新打分
Write-Host "`n[2/3] 重新计算分数..." -ForegroundColor Yellow
python -m papersentry score

# 生成报告
Write-Host "`n[3/3] 生成每日报告..." -ForegroundColor Yellow
python -m papersentry daily

Write-Host "`n========================================" -ForegroundColor Cyan
Write-Host "每日任务完成!" -ForegroundColor Green
Write-Host "========================================" -ForegroundColor Cyan
