@echo off
rem Bet365 automat - Windows: dvojklik na tento subor.
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0bet365-automat.ps1"
