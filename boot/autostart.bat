@echo off
rem Autostart entry: silently launch gateway, bot server, and all logged-in channels.
rem Keep this file ASCII-only: cmd.exe on Chinese Windows parses .bat as GBK,
rem and a UTF-8 comment here makes the whole file fail to parse.
cd /d "%~dp0.."
if not exist "data\logs" mkdir "data\logs"
".venv\Scripts\pythonw.exe" "boot\launcher.py" --watch >> "data\logs\launcher-stdout.log" 2>&1
