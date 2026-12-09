@echo off
REM Dev launcher for Windows — uses the MSYS2 UCRT64 Python.
REM pythonw + start keeps a console window from sticking around when
REM double-clicked. Adjust MSYS2 root below if yours is not C:\msys64.
set MSYS2=C:\msys64
start "" "%MSYS2%\ucrt64\bin\pythonw.exe" "%~dp0tuxcam.py" %*
