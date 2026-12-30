#!/usr/bin/env bash
# 容器入口：先拉起数据守护进程（后台），再前台运行主 server（uvicorn）。
# 主 server 在容器内前台运行（exec），保证容器存活；守护进程由容器生命周期管理。
set -u
cd /app
export PYTHONPATH=/app

PY=python
mkdir -p data logs

# 拉起数据守护进程（后台，日志进 /app/logs/）
for svc in \
    "news_engine:body/intel/news/engine.py" \
    "analyzer:body/analysis/analyzer.py" \
    "stock_engine:body/core/data_engine/stock_engine.py" \
    "fund_engine:body/core/data_engine/fund_engine.py"; do
    name="${svc%%:*}"
    script="${svc#*:}"
    "$PY" -u "$script" > "logs/${name}.log" 2>&1 < /dev/null &
    echo "启动 $name pid=$!"
done

# 前台主 server（exec 替换 shell，接收容器信号）
exec "$@"
