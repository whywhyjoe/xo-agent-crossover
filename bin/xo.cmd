@echo off
rem xo launcher: run `python -m xo` from any working directory.
rem The repo root is derived from this file's location, so the checkout can
rem live anywhere; cwd stays wherever the caller is, which is what keys the
rem project ledger.
setlocal
set "PYTHONPATH=%~dp0..;%PYTHONPATH%"
python -m xo %*
endlocal & exit /b %ERRORLEVEL%
