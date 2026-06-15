@echo off
setlocal
title Building SurveyPhotoOrganizer...
echo ============================================
echo  Survey Photo Organizer - EXE Build
echo ============================================
echo.

:: Check Python
python --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python not found.
    echo Please install Python from https://www.python.org/downloads/
    echo Make sure to check "Add python.exe to PATH" during install.
    pause
    exit /b 1
)
echo [OK] Python found:
python --version

:: Install/upgrade dependencies
echo.
echo [1/4] Installing dependencies...
python -m pip install --upgrade pip --quiet
python -m pip install pillow pywebview pyinstaller --upgrade --quiet
if errorlevel 1 (
    echo [ERROR] Failed to install dependencies.
    pause
    exit /b 1
)
echo [OK] Dependencies installed.

:: Convert ico.png to ico if present
echo.
echo [2/4] Checking for icon...
set ICON_ARG=
if exist "%~dp0ico.png" (
    echo Found ico.png - converting to .ico...
    python -c "from PIL import Image; img=Image.open('%~dp0ico.png'); sizes=[(16,16),(32,32),(48,48),(64,64),(128,128),(256,256)]; imgs=[img.resize(s,Image.LANCZOS) for s in sizes]; imgs[0].save('%~dp0ico.ico',format='ICO',sizes=sizes); print('[OK] ico.ico created')"
    if exist "%~dp0ico.ico" (
        set ICON_ARG=--icon "%~dp0ico.ico"
        echo [OK] Icon ready.
    ) else (
        echo [WARNING] Icon conversion failed - building without icon.
    )
) else (
    echo [INFO] No ico.png found - building without icon.
)

:: Run PyInstaller
echo.
echo [3/4] Compiling SurveyPhotoOrganizer.exe...
python -m PyInstaller ^
    --onefile ^
    --windowed ^
    --name SurveyPhotoOrganizer ^
    %ICON_ARG% ^
    --hidden-import webview ^
    --hidden-import webview.platforms.winforms ^
    --collect-all webview ^
    --clean ^
    "%~dp0photo_organizer.py"

if errorlevel 1 (
    echo.
    echo [ERROR] Compilation failed. See output above.
    pause
    exit /b 1
)

:: Move exe next to the bat file
echo.
echo [4/4] Copying exe to current folder...
copy /Y "%~dp0dist\SurveyPhotoOrganizer.exe" "%~dp0SurveyPhotoOrganizer.exe" >nul
if errorlevel 1 (
    echo [WARNING] Could not copy - find it in the dist\ subfolder.
) else (
    echo [OK] SurveyPhotoOrganizer.exe ready in:
    echo      %~dp0
)

:: Cleanup
rmdir /s /q "%~dp0build" >nul 2>&1
rmdir /s /q "%~dp0dist" >nul 2>&1
del /q "%~dp0SurveyPhotoOrganizer.spec" >nul 2>&1
del /q "%~dp0ico.ico" >nul 2>&1

echo.
echo ============================================
echo  Done! Run SurveyPhotoOrganizer.exe
echo ============================================
echo.
pause