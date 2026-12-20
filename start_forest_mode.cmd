@echo off
title ESP32-CAM Forest Low-Bandwidth Publisher
cd /d "%~dp0"
echo ========================================================
echo   Starting ESP32-CAM Forest Mode (Low-Network + AI)
echo   - Strictly USB-to-TTL ESP32-CAM Serial
echo   - Offline Wildlife + Human Detection
echo   - Local Capture Archival + Low-BW Heartbeat
echo ========================================================
python publisher.py --forest %*
pause
