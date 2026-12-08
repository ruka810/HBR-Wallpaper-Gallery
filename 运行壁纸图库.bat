@echo off
rem HBR 壁纸图库 启动器（便携版，无需固定 Python 安装路径）
setlocal
cd /d "%~dp0"

rem ---- 选择解释器：优先虚拟环境，其次 pythonw/pyw，最后隐藏窗口的 python ----
set "PYW="
set "PYEXE="
set "PYARGS="
if exist "%~dp0.venv\Scripts\pythonw.exe" (
  set "PYW=%~dp0.venv\Scripts\pythonw.exe"
  set "PYEXE=%~dp0.venv\Scripts\python.exe"
) else (
  where pythonw.exe >nul 2>&1 && set "PYW=pythonw.exe"
  where python.exe >nul 2>&1 && set "PYEXE=python.exe"
  if not defined PYW (
    where pyw.exe >nul 2>&1 && set "PYW=pyw.exe"
    where py.exe >nul 2>&1 && set "PYEXE=py.exe" && set "PYARGS=-3 "
  )
)
if not defined PYEXE set "PYEXE=%PYW%"

if not defined PYEXE (
  echo [错误] 未检测到 Python。请先安装 Python 3.11 或更高版本，
  echo        安装时勾选 "Add Python to PATH"，然后重新双击本文件。
  echo        下载地址: https://www.python.org/downloads/
  pause
  exit /b 1
)

rem ---- 依赖预检：Pillow / UnityPy 缺失时提示安装 ----
"%PYEXE%" %PYARGS% -c "import PIL, UnityPy" >nul 2>&1
if errorlevel 1 (
  echo [提示] 缺少依赖 Pillow 或 UnityPy，图库无法解码游戏贴图。
  choice /C YN /M "是否现在安装依赖"
  if errorlevel 2 (
    echo 已取消。可稍后手动执行：python -m pip install -r "%~dp0requirements.txt"
    pause
    exit /b 1
  )
  "%PYEXE%" %PYARGS% -m pip install -r "%~dp0requirements.txt"
  if errorlevel 1 (
    echo.
    echo [错误] 依赖安装失败，请检查网络后重试。
    echo    "%PYEXE%" %PYARGS% -m pip install -r "%~dp0requirements.txt"
    pause
    exit /b 1
  )
  "%PYEXE%" %PYARGS% -c "import PIL, UnityPy" >nul 2>&1
  if errorlevel 1 (
    echo [错误] 依赖仍不可用，请查看上方 pip 输出。
    pause
    exit /b 1
  )
)

rem ---- 启动（pythonw 无控制台；没有 pythonw 时隐藏窗口运行 python）----
if defined PYW (
  start "" "%PYW%" %PYARGS% "%~dp0hbr_gallery.pyw"
  if not errorlevel 1 exit /b
)
powershell.exe -NoProfile -NonInteractive -Command "Start-Process -FilePath '%PYEXE%' -ArgumentList '%PYARGS%hbr_gallery.pyw' -WindowStyle Hidden -ErrorAction Stop"
if errorlevel 1 (
  echo.
  echo 图库进程无法启动。请检查依赖是否完整：
  echo    "%PYEXE%" %PYARGS% -m pip install -r "%~dp0requirements.txt"
  echo 详细错误见日志：%~dp0logs\app.log
  pause
)
