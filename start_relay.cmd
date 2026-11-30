@echo off
title ESP32-CAM Relay Server
cd /d "%~dp0relay-server"
echo Starting Relay Server on http://localhost:3001 ...
node server.js
pause
