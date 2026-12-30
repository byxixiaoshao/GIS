#!/usr/bin/env bash
# 一键（重新）启动金融监控。应用/容器重启后跑一次即可恢复。
# 用法: bash ~/workspace/start_all.sh
# 可用环境变量覆盖默认值：PY / UVICORN / PORT（Windows 用 start_all.bat）。
set -u
cd "$(dirname "$0")"

PY=${PY:-/root/monitor-venv/bin/python}
UVICORN=${UVICORN:-/root/monitor-venv/bin/uvicorn}
PORT=${PORT:-8000}
export PYTHONPATH=/root/workspace   # 绝对路径：任意 cwd 启动守护进程均可 import body.*（原相对 body 仅 cd 到根时可用）
mkdir -p logs data

# LLM 配置统一在 api.yml [llm]（base_url/api_key/model）；无需环境变量。
# 若需临时覆盖 GOLD 等环境变量，可在此自行 export。

# 停止旧实例（按 comm 精确匹配，避免 pkill -f 误伤上层进程；
# uvicorn 再按 args 收窄到本项目入口，不杀同机的其他服务）
for pat in body/intel/news/engine.py body/analysis/analyzer.py body/core/data_engine/stock_engine.py body/core/data_engine/fund_engine.py; do
    ps -eo pid,comm,args | awk -v p="$pat" '$2=="python" && index($0,p) {print $1}' \
        | while read -r pid; do kill "$pid" 2>/dev/null; done
done
ps -eo pid,comm,args | awk '$2=="uvicorn" && index($0,"body.external.webui.main") {print $1}' \
    | while read -r pid; do kill "$pid" 2>/dev/null; done
sleep 1

start() {  # $1=名称 $2=日志 $3=命令...
    local name="$1" logf="$2"; shift 2
    setsid nohup "$@" > "logs/$logf" 2>&1 < /dev/null &
    echo "启动 $name pid=$!"
}

start "news_engine"   "news_engine.log"   "$PY" -u body/intel/news/engine.py
start "analyzer"      "analyzer.log"      "$PY" -u body/analysis/analyzer.py
start "stock_engine"  "stock_engine.log"  "$PY" -u body/core/data_engine/stock_engine.py
start "fund_engine"   "fund_engine.log"   "$PY" -u body/core/data_engine/fund_engine.py

# main server 统一（webui + api_v1 + mcp——一个 server 8000）
# PRoot/ARM 下 uvicorn worker + OpenBLAS 多线程会 segfault（worker 变僵尸、服务 000），
# 故不指定 --workers，单进程即可。
start "main_server"   "main_server.log"   "$UVICORN" body.external.webui.main:app --host 0.0.0.0 --port "$PORT" --reload --reload-dir body

echo "等待 8 秒后自检 ..."
sleep 8
curl -s -m 5 -o /dev/null -w "HTTP %{http_code}\n" "http://127.0.0.1:$PORT/"
echo "完成。日志见 logs/。"
