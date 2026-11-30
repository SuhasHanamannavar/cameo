@echo off
title ESP32-CAM Surveillance Publisher
cd /d "%~dp0"
echo ========================================================
echo   Starting Adaptive Publisher
echo   - Tries USB Serial (ESP32-CAM)
echo   - Automatically falls back to Laptop Webcam if no port
echo ========================================================
python publisher.py %*
pause
