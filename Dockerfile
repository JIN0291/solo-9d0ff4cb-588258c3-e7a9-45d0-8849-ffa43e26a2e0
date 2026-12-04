FROM python:3.12-slim

# 尽量减少运行期噪声：不写 .pyc、日志直出
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    WEB_HOST=0.0.0.0 \
    WEB_PORT=8000

WORKDIR /app

# 先装依赖，利用 Docker 层缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝应用、样例负载、自测脚本与单元测试
# （UDP 试跑端口 9101-9103 仅在容器内 loopback 使用）
COPY app ./app
COPY samples ./samples
COPY scripts ./scripts
COPY tests ./tests

# 运行期结果目录（宿主机可通过 compose 卷挂载 reports/ 与 data/）
RUN mkdir -p /app/data/runs /app/reports

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=3s --start-period=4s --retries=10 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=2).status == 200 else 1)"

# 默认启动 Flask 页面；自测可覆盖 command，例如：
#   docker compose run --rm selftest
CMD ["python", "-m", "app.server"]
