@echo off
setlocal
cd /d "%~dp0"
title FolioRestorer

REM --- najdi Python 3.10+ ---
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY (
    echo Python 3.10 nebo novejsi nebyl nalezen.
    echo Nainstalujte ho z https://www.python.org/downloads/ a pri instalaci
    echo zaskrtnete volbu "Add python.exe to PATH".
    goto :chyba
)
%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if errorlevel 1 (
    echo Nalezeny Python je prilis stary - potrebuji verzi 3.10 nebo novejsi.
    goto :chyba
)

REM --- prvni spusteni: vytvor prostredi a nainstaluj knihovny ---
if not exist ".venv\Scripts\python.exe" (
    echo Prvni spusteni: pripravuji prostredi...
    %PY% -m venv .venv
    if errorlevel 1 goto :chyba
)
REM --- otisk requirements.txt (pocita Python, nezavisi na jazyku Windows) ---
set "HASH="
for /f "usebackq delims=" %%H in (`.venv\Scripts\python.exe hash_zavislosti.py`) do set "HASH=%%H"
if not defined HASH set "HASH=neznamy"
set "ULOZENY="
if exist ".venv\.nainstalovano" set /p ULOZENY=<".venv\.nainstalovano"
if not "%HASH%"=="%ULOZENY%" (
    echo Instaluji nebo aktualizuji potrebne knihovny - je potreba internet...
    if exist "wheels" (
        ".venv\Scripts\python.exe" -m pip install --no-index --find-links=wheels -r requirements.txt
    ) else (
        ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    )
    if errorlevel 1 goto :chyba
    >".venv\.nainstalovano" echo %HASH%
    if errorlevel 1 goto :chyba
)

".venv\Scripts\python.exe" server.py %*
if errorlevel 1 goto :chyba
REM Po ukonceni programu se zavre i toto okno konzole
exit

:chyba
echo.
echo Spusteni se nezdarilo - viz hlaseni vyse.
pause
exit /b 1
