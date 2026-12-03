@echo off
rem Install this clone's skills for an orchestrator: ~/.claude/skills by
rem default (Claude Code, CLI and desktop alike), $CODEX_HOME/skills with
rem `--target codex`, both with `--target all`. Re-run after any pull that
rem touches skill/. Alias for `xo.cmd install-skills`; it exists so a fresh
rem machine has one file to run before xo itself is on PATH.
setlocal
set "PYTHONPATH=%~dp0..;%PYTHONPATH%"
python -m xo install-skills %*
endlocal & exit /b %ERRORLEVEL%
