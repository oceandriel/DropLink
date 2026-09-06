@echo off
chcp 65001 >nul
cd /d %~dp0
title LanShare

REM 后台等待 2 秒后自动打开浏览器（不阻塞服务器启动）
start "" /min powershell -Command "Start-Sleep -Seconds 2; Start-Process http://localhost:8090"

REM 启动服务器（当前窗口显示日志和局域网地址）
python server.py
pause