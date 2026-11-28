@echo off
chcp 65001 >nul
cd /d "%~dp0channels\ilink"
echo 为第二个机器人生成登录二维码...
echo 请让 Hx_xH7 用她的手机微信扫码并确认登录。
echo.
set ILINK_STATE=state2.json&& set ILINK_QR=qrcode2.png&& set ILINK_LOG=login2.log&& node qr.mjs
pause
