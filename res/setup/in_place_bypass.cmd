@echo off
REM SmartBoot Windows 11 In-Place Upgrade Wrapper (Hardware Check Bypass)
setlocal
set "SETUP_DIR=%~dp0"
if not exist "%SETUP_DIR%setup.exe" (
    echo Error: setup.exe not found in %SETUP_DIR%
    exit /b 1
)
echo Launching Windows Setup in Server mode to bypass TPM/RAM/SecureBoot checks...
"%SETUP_DIR%setup.exe" /Product Server %*
