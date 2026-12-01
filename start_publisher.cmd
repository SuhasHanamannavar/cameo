@echo off
title ESP32-CAM USB-to-TTL Publisher
cd /d "%~dp0"
echo ========================================================
echo   Starting ESP32-CAM USB-to-TTL Serial Publisher
echo ========================================================
python publisher.py %*
pause
