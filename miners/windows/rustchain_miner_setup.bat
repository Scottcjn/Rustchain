@echo off
setlocal enabledelayedexpansion
set "SCRIPT_DIR=%~dp0"
set "REQUIREMENTS=%SCRIPT_DIR%requirements-miner.txt"
set "PYTHON_URL=https://www.python.org/ftp/python/3.11.5/python-3.11.5-amd64.exe"
set "PYTHON_INSTALLER=%SCRIPT_DIR%python-3.11.5-amd64.exe"
set "MINER_URL=https://raw.githubusercontent.com/Scottcjn/Rustchain/main/miners/windows/rustchain_windows_miner.py"
set "MINER_SCRIPT=%SCRIPT_DIR%rustchain_windows_miner.py"
set "MINER_SHA256=ac2377f2b849a09ef0efe8698ec2c7cbb435346cff8ade748be2ed3fdbd65a55"
set "CRYPTO_URL=https://raw.githubusercontent.com/Scottcjn/Rustchain/main/miners/windows/miner_crypto.py"
set "CRYPTO_SCRIPT=%SCRIPT_DIR%miner_crypto.py"
set "CRYPTO_SHA256=a7fcaa473312604e82d6d0cdf95ce5642dab2204e7da65e739e83c1dad4f2cfe"

echo.
echo === RustChain Windows Miner Bootstrap ===
echo.

:check_python
python --version >nul 2>&1
if not errorlevel 1 (
    goto :python_ready
)
echo Python 3.11+ not found. Downloading official installer...
if not exist "%PYTHON_INSTALLER%" (
    powershell -Command "Invoke-WebRequest -UseBasicParsing -Uri '%PYTHON_URL%' -OutFile '%PYTHON_INSTALLER%'"
)
echo Running Python installer (silent, includes Tcl/Tk for tkinter)...
start /wait "" "%PYTHON_INSTALLER%" /quiet InstallAllUsers=1 PrependPath=1 Include_pip=1 Include_tcltk=1
goto :check_python

:python_ready
echo Python detected.
echo Checking tkinter availability...
python -c "import tkinter" >nul 2>&1
if errorlevel 1 (
    echo WARNING: tkinter is missing in this Python install.
    echo Attempting to install/repair official Python with Tcl/Tk enabled...
    if not exist "%PYTHON_INSTALLER%" (
        powershell -Command "Invoke-WebRequest -UseBasicParsing -Uri '%PYTHON_URL%' -OutFile '%PYTHON_INSTALLER%'"
    )
    start /wait "" "%PYTHON_INSTALLER%" /quiet InstallAllUsers=1 PrependPath=1 Include_pip=1 Include_tcltk=1
)

python -m pip install --upgrade pip
echo Installing miner dependencies...
python -m pip install -r "%REQUIREMENTS%"
if errorlevel 1 (
    echo.
    echo ERROR: Installing the miner dependencies failed. Setup is NOT complete.
    echo        The miner needs "requests" to run and "PyNaCl" to sign its
    echo        attestations. Fix the pip error above and re-run this script.
    exit /b 1
)

if exist "%MINER_SCRIPT%" (
    echo Keeping existing miner script: "%MINER_SCRIPT%"
) else (
    echo Downloading the latest miner script...
    powershell -Command "Invoke-WebRequest -UseBasicParsing -Uri '%MINER_URL%' -OutFile '%MINER_SCRIPT%'"
)
call :verify_miner
if errorlevel 1 exit /b 1

REM Download miner_crypto.py (Ed25519 signing module — protects against
REM wallet hijack via MITM). Without this file (or without PyNaCl) the miner
REM can only send UNSIGNED attestations, so a failed download is a setup
REM failure, not a warning.
if exist "%CRYPTO_SCRIPT%" (
    echo Keeping existing crypto module: "%CRYPTO_SCRIPT%"
) else (
    echo Downloading miner_crypto.py, the Ed25519 signing module...
    powershell -Command "Invoke-WebRequest -UseBasicParsing -Uri '%CRYPTO_URL%' -OutFile '%CRYPTO_SCRIPT%'"
)
if not exist "%CRYPTO_SCRIPT%" (
    echo.
    echo ERROR: miner_crypto.py could not be downloaded from:
    echo        %CRYPTO_URL%
    echo        Setup is NOT complete. Without it the miner cannot sign its
    echo        attestations with Ed25519. Check your network connection and
    echo        re-run this setup script.
    exit /b 1
)
call :verify_crypto
if errorlevel 1 exit /b 1

echo.
echo Miner is ready. Run:
echo    python "%MINER_SCRIPT%"
echo If you still get a tkinter error, run headless:
echo    python "%MINER_SCRIPT%" --headless --wallet YOUR_WALLET_ID --node https://rustchain.org
echo You can create a scheduled task or shortcut to keep it running.

REM Verify the bundled exe starts. A nonzero exit code here means the
REM bundle is broken (e.g. missing tkinter) and setup must fail loudly.
if exist "%SCRIPT_DIR%rustchain_windows_miner.exe" (
    echo Verifying bundled miner executable...
    "%SCRIPT_DIR%rustchain_windows_miner.exe" --help >nul 2>&1
    if errorlevel 1 (
        echo.
        echo ERROR: rustchain_windows_miner.exe failed to start.
        echo        The bundle may be missing runtime dependencies.
        exit /b 1
    )
)
goto :eof

:verify_miner
if not exist "%MINER_SCRIPT%" (
    echo ERROR: Miner script was not downloaded.
    exit /b 1
)
set "ACTUAL_MINER_SHA256="
for /f "usebackq delims=" %%H in (`powershell -NoProfile -Command "(Get-FileHash -Algorithm SHA256 -Path '%MINER_SCRIPT%').Hash.ToLowerInvariant()"`) do set "ACTUAL_MINER_SHA256=%%H"
if /I not "!ACTUAL_MINER_SHA256!"=="%MINER_SHA256%" (
    echo ERROR: Miner script SHA-256 mismatch.
    echo Expected: %MINER_SHA256%
    echo Actual:   !ACTUAL_MINER_SHA256!
    del /f /q "%MINER_SCRIPT%" >nul 2>&1
    exit /b 1
)
echo Miner script checksum verified.
exit /b 0

:verify_crypto
if not exist "%CRYPTO_SCRIPT%" (
    echo ERROR: Crypto module was not downloaded.
    exit /b 1
)
set "ACTUAL_CRYPTO_SHA256="
for /f "usebackq delims=" %%H in (`powershell -NoProfile -Command "(Get-FileHash -Algorithm SHA256 -Path '%CRYPTO_SCRIPT%').Hash.ToLowerInvariant()"`) do set "ACTUAL_CRYPTO_SHA256=%%H"
if /I not "!ACTUAL_CRYPTO_SHA256!"=="%CRYPTO_SHA256%" (
    echo ERROR: Crypto module SHA-256 mismatch.
    echo Expected: %CRYPTO_SHA256%
    echo Actual:   !ACTUAL_CRYPTO_SHA256!
    del /f /q "%CRYPTO_SCRIPT%" >nul 2>&1
    exit /b 1
)
echo Crypto module checksum verified.
exit /b 0
