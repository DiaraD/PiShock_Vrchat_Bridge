@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>&1
if %errorlevel%==0 (py -3 -m venv .venv) else (python -m venv .venv)
if errorlevel 1 goto fail
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
python -m pip install -r requirements.txt "pyinstaller>=6.12,<7" "pytest>=8,<10"
if errorlevel 1 goto fail
python -m pytest -q
if errorlevel 1 goto fail
python -m PyInstaller --clean --noconfirm --onefile --windowed --name PiShock-VRChat-Bridge --icon bridge\icon.ico --add-data "bridge\icon.ico;bridge" --collect-submodules websockets --collect-submodules zeroconf main.py
if errorlevel 1 goto fail
echo.
echo Finished: dist\PiShock-VRChat-Bridge.exe
pause
exit /b 0
:fail
echo Build failed. See the messages above.
pause
exit /b 1
