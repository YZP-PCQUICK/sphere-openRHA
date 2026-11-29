@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [1/3] 启动机器人服务...
start "bot-service" /min .venv\Scripts\python.exe -m bot.main serve
timeout /t 5 /nobreak >nul

echo [2/3] 连接账号 1（对应 state.json）...
start "wechat-bot-1" /min cmd /c "cd /d %~dp0channels\ilink && node channel.mjs"

if exist "channels\ilink\state2.json" (
  echo [3/3] 连接账号 2（对应 state2.json）...
  start "wechat-bot-2" /min cmd /c "cd /d %~dp0channels\ilink && set ILINK_STATE=state2.json&& node channel.mjs"
) else (
  echo [3/3] 账号 2 还没登录。运行 login2.bat 扫码。
)

echo.
echo 两个账号共用同一套记忆和同一个模型网关。
pause
