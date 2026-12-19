# -*- coding: utf-8 -*-
<#
    Z-Library 独立客户端 —— 一键打包脚本

    用法：
        powershell -ExecutionPolicy Bypass -File .\build_exe.ps1              # 目录版（推荐）
        powershell -ExecutionPolicy Bypass -File .\build_exe.ps1 -Mode onefile # 单文件版
        powershell -ExecutionPolicy Bypass -File .\build_exe.ps1 -Mode both

    说明：
      * PyInstaller 装到 .pylibs（--target），不动系统 Python 环境；
      * 构建缓存放 .pyinstaller / build_dir，随时可删；
      * 输出目录版 ZlibStandalone\ 或单文件 dist\。
#>
param(
    [ValidateSet("onedir", "onefile", "both")]
    [string]$Mode = "onedir",
    [string]$Python = "python"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

Write-Host "==> 准备 PyInstaller" -ForegroundColor Cyan
$libs = Join-Path $root ".pylibs"
if (-not (Test-Path (Join-Path $libs "PyInstaller"))) {
    & $Python -m pip install --no-cache-dir --disable-pip-version-check -q --target $libs pyinstaller
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller 安装失败" }
}

$env:PYTHONPATH = $libs
$env:PYINSTALLER_CONFIG_DIR = Join-Path $root ".pyinstaller"

$ico = Join-Path $root "icon.ico"
$png = Join-Path $root "icon.png"
$common = @(
    "--noconfirm", "--clean", "--windowed",
    "--name", "ZlibStandalone",
    "--icon", $ico,
    "--add-data", "$png;.",
    "--hidden-import", "zl_browser",
    "--workpath", "build_dir",
    "--specpath", "build_dir"
)

if ($Mode -in @("onedir", "both")) {
    Write-Host "==> 构建目录版（ZlibStandalone\）" -ForegroundColor Cyan
    & $Python -m PyInstaller @common --onedir --distpath dist_dir app.py
    if ($LASTEXITCODE -ne 0) { throw "目录版构建失败" }
    Copy-Item "config.json" "dist_dir\ZlibStandalone\config.json" -Force
    Write-Host "    完成：dist_dir\ZlibStandalone\ZlibStandalone.exe" -ForegroundColor Green
}

if ($Mode -in @("onefile", "both")) {
    Write-Host "==> 构建单文件版（dist\ZlibStandalone.exe）" -ForegroundColor Cyan
    & $Python -m PyInstaller @common --onefile --distpath dist app.py
    if ($LASTEXITCODE -ne 0) { throw "单文件版构建失败" }
    Copy-Item "config.json" "dist\config.json" -Force
    Write-Host "    完成：dist\ZlibStandalone.exe" -ForegroundColor Green
    Write-Host "    注意：单文件版首次启动要解包到 %TEMP%，可能被杀软拦截写入；被拦就改用目录版。" -ForegroundColor Yellow
}

Write-Host "==> 全部完成" -ForegroundColor Green
