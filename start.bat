@echo off
cd /d "%~dp0"
title Akilli Disk ve Klasor Boyut Yoneticisi

if not exist "disk_yoneticisi.py" (
    echo [HATA] "disk_yoneticisi.py" dosyasi bu klasorde bulunamadi!
    echo Lutfen baslat.bat ile disk_yoneticisi.py dosyasini ayni klasore koyun.
    pause
    exit /b 1
)

if exist "venv\Scripts\python.exe" (
    if exist "venv\.kurulum_tamam" (
        goto :BASLAT
    )
)

:KURULUM
echo ============================================================
echo   Ilk Kurulum Baslatiliyor (Sanal Ortam - venv)
echo ============================================================

set "PY_CMD="
python -c "import sys, tkinter, sqlite3" >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=python"
    goto :PY_BULUNDU
)

py -3 -c "import sys, tkinter, sqlite3" >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=py -3"
    goto :PY_BULUNDU
)

echo.
echo [HATA] Sistemde uygun Python veya tkinter bulunamadi!
echo Lutfen python.org adresinden Python 3 yukleyin ve kurulumda
echo "Add Python to PATH" ile "tcl/tk and IDLE" seceneklerini isaretleyin.
pause
exit /b 1

:PY_BULUNDU
echo [1/3] Python bulundu (%PY_CMD%). Sanal ortam olusturuluyor...
%PY_CMD% -m venv venv
if errorlevel 1 (
    echo [HATA] venv olusturulamadi!
    pause
    exit /b 1
)

echo [2/3] Sanal ortam aktif ediliyor...
call "venv\Scripts\activate.bat"

echo [3/3] Bilesenler hazirlaniyor...
python -m pip install --upgrade pip >nul 2>&1
pip install send2trash >nul 2>&1

echo ok > "venv\.kurulum_tamam"
echo Kurulum tamamlandi!
echo.

:BASLAT
call "venv\Scripts\activate.bat"
echo Program baslatiliyor...
python "disk_yoneticisi.py"

if errorlevel 1 (
    echo.
    echo [UYARI] Program bir hata ile kapandi.
    pause
)
exit /b 0