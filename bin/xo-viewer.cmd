@echo off
rem xo viewer: ensure the server is running, then open it in a chromeless
rem Edge app-mode window (docks beside an editor at sidebar width).
rem Companion product, not an xo feature -- see viewer\README.md.
rem For a foreground server without a window: python viewer\server.py
setlocal
python "%~dp0..\viewer\open.py" %*
endlocal & exit /b %ERRORLEVEL%
