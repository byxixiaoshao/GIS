#!/usr/bin/env bash
# 一键（重新）启动金融监控的三个守护进程。应用/容器重启后跑一次即可恢复。
# 用法: bash ~/workspace/start_all.sh
# 可用环境变量覆盖默认值：PY / STREAMLIT / UVICORN / PORT（Windows 用 start_all.bat）。
set -u
cd "$(dirname "$0")"

PY=${PY:-/root/monitor-venv/bin/python}
UVICORN=${UVICORN:-/root/monitor-venv/bin/uvicorn}
PORT=${PORT:-8000}
WEBAPP_DIR="$(pwd)/monitor"
mkdir -p logs data

# LLM 配置统一在 api.yml [llm]（base_url/api_key/model）；无需环境变量，
# 故不再 source .llm.env（该文件已删除）。留空 = 不可用（analyzer 自动禁用 / 报告规则降级）。
# 若需临时覆盖 GOLD 等环境变量，可在此自行 export。

# 停止旧实例（按 comm 精确匹配，避免 pkill -f 误伤上层进程；
# uvicorn 再按 args 收窄到本项目入口，不杀同机的其他服务）
for pat in monitor/news_engine.py monitor/analyzer.py monitor/stock_engine.py monitor/fund_engine.py; do
    ps -eo pid,comm,args | awk -v p="$pat" '$2=="python" && index($0,p) {print $1}' \
        | while read -r pid; do kill "$pid" 2>/dev/null; done
done
ps -eo pid,comm,args | awk '$2=="uvicorn" && index($0,"webapp.main") {print $1}' \
    | while read -r pid; do kill "$pid" 2>/dev/null; done
sleep 1

start() {  # $1=名称 $2=日志 $3=命令...
    local name="$1" logf="$2"; shift 2
    setsid nohup "$@" > "logs/$logf" 2>&1 < /dev/null &
    echo "启动 $name pid=$!"
}

start "news_engine"   "news_engine.log"   "$PY" -u monitor/news_engine.py
start "analyzer"      "analyzer.log"      "$PY" -u monitor/analyzer.py
start "stock_engine"  "stock_engine.log"  "$PY" -u monitor/stock_engine.py
start "fund_engine"   "fund_engine.log"   "$PY" -u monitor/fund_engine.py

# FastAPI + htmx 前端（默认 8000；Streamlit 已删除，不再并行保留）
# PRoot/ARM 下 uvicorn worker + OpenBLAS 多线程会 segfault（worker 变僵尸、服务 000），
# 故禁用 --reload 并用 env 把 BLAS/OpenMP 锁单线程（仅作用于该 uvicorn 进程）。
start "fastapi" "fastapi.log" env OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 \
    "$UVICORN" webapp.main:app \
    --host 0.0.0.0 --port "$PORT" --app-dir "$WEBAPP_DIR"

sleep 6
echo "--- 状态 ---"
ps -eo pid,comm,args | awk '$2=="python"&&/news_engine|analyzer|stock_engine|fund_engine/||$2=="uvicorn"{print $1,$2}'
curl -s -m 5 -o /dev/null -w "$PORT HTTP %{http_code}\n" "http://127.0.0.1:$PORT/"
