@echo off
title ESP32-CAM Public HTTPS Tunnel (Cloudflare)
echo ========================================================
echo   Starting Public HTTPS Link for http://localhost:3001
echo   Look for the https://*.trycloudflare.com URL below
echo ========================================================
"E:\cameramodule\tools\cloudflared.exe" tunnel --url http://localhost:3001
pause
