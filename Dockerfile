# finance-macro 服务容器镜像
# 主服务：uvicorn body.external.webui.main:app（端口 8000，WebUI + api_v1 + MCP）
# 基础镜像需 ≥ Python 3.12（与开发 venv /root/monitor-venv 对齐，3.12.16）
FROM python:3.12-slim

# 构建期系统依赖：curl_cffi/akshare 等可能需编译，akshare 需要 lxml/requests 等纯 Python 可装
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc g++ \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app

WORKDIR /app

# 先装依赖（利用层缓存；streamlit/plotly 为旧版 Streamlit UI，主服务不依赖，省略以减小镜像）
COPY requirements-docker.txt /app/requirements-docker.txt
RUN pip install --no-cache-dir -r /app/requirements-docker.txt

# 拷贝应用代码（api.yml 配置 + body 包 + 静态资源）
COPY . /app

# 数据/日志目录（compose 会挂载 data 卷）
RUN mkdir -p /app/data /app/logs

EXPOSE 8000

# 启动：先拉起 4 个数据守护进程，再前台运行主 server（保持容器存活）
COPY docker_entrypoint.sh /app/docker_entrypoint.sh
RUN chmod +x /app/docker_entrypoint.sh
ENTRYPOINT ["/app/docker_entrypoint.sh"]

CMD ["uvicorn", "body.external.webui.main:app", "--host", "0.0.0.0", "--port", "8000"]
