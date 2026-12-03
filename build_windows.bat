@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul

echo [1/3] Installing build dependencies (pyinstaller, pywebview)...
python -m pip install --upgrade pyinstaller pywebview
if errorlevel 1 goto :err

echo [2/3] Building RTSP-Split.exe ...
python -m PyInstaller --noconfirm --clean --windowed --name RTSP-Split ^
  --add-data "app\static;app\static" --collect-submodules webview run.py
if errorlevel 1 goto :err

echo [3/3] Copying the offline runtime (bin folder) next to the exe...
if exist "dist\RTSP-Split\bin" rmdir /S /Q "dist\RTSP-Split\bin"
xcopy /E /I /Y "bin" "dist\RTSP-Split\bin" >nul
if errorlevel 1 goto :err

echo.
echo Build finished: dist\RTSP-Split\RTSP-Split.exe
echo Keep the bin folder next to the exe (ffmpeg + mediamtx for offline use).
pause
exit /b 0

:err
echo.
echo Build failed - see the messages above.
pause
exit /b 1
