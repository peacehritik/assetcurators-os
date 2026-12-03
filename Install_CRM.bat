@echo off
setlocal
cd /d "%~dp0"
title Domain Portfolio CRM - Installer
echo.
echo  ============================================
echo    DOMAIN PORTFOLIO CRM - INSTALLATION
echo  ============================================
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0Install_CRM.ps1" %*
echo.
pause
