@echo off
chcp 65001 >nul
cd /d "%~dp0"
python router_usage.py report
python router_usage.py report --month
pause
