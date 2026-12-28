@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set VERSION=%1
if "%VERSION%"=="" set VERSION=1.0.0

echo [1/3] 正在使用 PyInstaller 打包 Windows x64 可执行程序...
python -m PyInstaller build\CodexSwitcher.spec --noconfirm
if errorlevel 1 (
  echo [错误] PyInstaller 打包失败，请确认已安装依赖：pip install -r requirements.txt pyinstaller
  pause
  exit /b 1
)

if not exist Output mkdir Output
echo [2/3] 正在打包免安装绿色版 zip...
powershell -NoProfile -Command "Compress-Archive -Path 'dist\CodexSwitcher\*' -DestinationPath 'Output\CodexSwitcher-v%VERSION%-win-x64-portable.zip' -Force"

echo [3/3] 正在检测 Inno Setup 6 以生成 x64 安装包...
set ISCC=
if exist "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" set "ISCC=C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
if exist "C:\Program Files\Inno Setup 6\ISCC.exe" set "ISCC=C:\Program Files\Inno Setup 6\ISCC.exe"

if "%ISCC%"=="" (
  echo [提示] 本机未安装 Inno Setup 6，已产出绿色版：dist\CodexSwitcher\CodexSwitcher.exe
  echo        如需本机生成 Setup.exe 安装包，可执行：winget install JRSoftware.InnoSetup
  echo        或直接推送 Git Tag 到 GitHub，由 GitHub Actions 自动生成并发布 Release！
) else (
  "%ISCC%" /DMyAppVersion=%VERSION% installer\CodexSwitcher.iss
  if errorlevel 1 (
    echo [错误] Inno Setup 编译失败
    pause
    exit /b 1
  )
  echo [完成] 安装包已生成在 Output\ 目录！
)
echo.
dir Output
pause
