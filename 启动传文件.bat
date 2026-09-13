@echo off
chcp 65001 >nul
cd /d %~dp0
title LanShare

REM 启动服务器（当前窗口显示日志和局域网地址）
python server.py
pause