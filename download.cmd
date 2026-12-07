@echo off
py -3 "%~dp0download.py" %*
exit /b %errorlevel%
