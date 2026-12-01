@echo off
rem Einmalig per Doppelklick: legt "Trade Journal" mit Kerzen-Icon auf dem
rem Desktop und im Startmenue an (von dort an die Taskleiste anheftbar).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0create_shortcuts.ps1"
echo.
pause
