@echo off
REM 一键（重新）启动信息栈（Windows 版，对应 start_all.sh）。
REM 默认用 PATH 里的 python；可用 set PY=C:\path\python.exe 覆盖后重跑。
REM 提示：Windows 下 uvicorn 无独立可执行文件，统一用 python -m 方式启动。
setlocal enableextensions
cd /d "%~dp0"
if not defined PY set "PY=python"
if not defined PORT set "PORT=8000"
set "PYTHONPATH=body"
if not exist logs mkdir logs
if not exist data mkdir data

REM LLM 配置统一在 api.yml [llm]（base_url/api_key/model）；无需环境变量。
REM 若需临时覆盖 GOLD 等环境变量，可在此自行 set。

REM 停止旧实例：按命令行精确匹配本项目入口，不用宽泛的 taskkill /im python.exe
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "Get-CimInstance Win32_Process -Filter \"Name like 'python%%'\" | Where-Object { $_.CommandLine -match 'body[\\/](intel[\\/]news[\\/]engine|analysis[\\/]analyzer|core[\\/]data_engine[\\/](stock_engine|fund_engine))\\.py|body\\.external\\.webui\\.main' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1
timeout /t 2 /nobreak >nul

echo 启动 news_engine / analyzer / stock_engine / fund_engine ...
start "body_news_engine" /min cmd /c "\"%PY%\" -u body\intel\news\engine.py > logs\news_engine.log 2>&1"
start "body_analyzer" /min cmd /c "\"%PY%\" -u body\analysis\analyzer.py > logs\analyzer.log 2>&1"
start "body_stock_engine" /min cmd /c "\"%PY%\" -u body\core\data_engine\stock_engine.py > logs\stock_engine.log 2>&1"
start "body_fund_engine" /min cmd /c "\"%PY%\" -u body\core\data_engine\fund_engine.py > logs\fund_engine.log 2>&1"

echo 启动 main server（%PORT%）...
start "body_main_server" /min cmd /c "\"%PY%\" -m uvicorn body.external.webui.main:app --host 0.0.0.0 --port %PORT% --reload --reload-dir body > logs\main_server.log 2>&1"

echo 等待 8 秒后自检 ...
timeout /t 8 /nobreak >nul
curl -s -m 5 -o nul -w "%PORT% HTTP %%{http_code}\n" "http://127.0.0.1:%PORT%/"
echo 完成。日志见 logs\。
endlocal
