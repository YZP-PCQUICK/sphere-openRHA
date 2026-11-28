@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [1/3] 启动 DeepSeek 机器人服务...
start "deepseek-bot" /min .venv\Scripts\python.exe -m bot.main serve
timeout /t 5 /nobreak >nul

echo [2/3] 连接机器人 1（扫码人：爸爸）...
start "wechat-bot-1" /min cmd /c "cd /d %~dp0channels\ilink && node channel.mjs"

if exist "channels\ilink\state2.json" (
  echo [3/3] 连接机器人 2（扫码人：妈妈）...
  start "wechat-bot-2" /min cmd /c "cd /d %~dp0channels\ilink && set ILINK_STATE=state2.json&& node channel.mjs"
) else (
  echo [3/3] 机器人 2 还没登录。等妈妈能扫码时，运行 login2.bat。
)

echo.
echo 两个人用的是同一个机器人性格、同一套记忆、同一个 API。
pause
