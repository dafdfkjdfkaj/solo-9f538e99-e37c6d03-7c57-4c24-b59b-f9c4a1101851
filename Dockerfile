FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    REGRESSION_DATA_DIR=/app/data \
    REGRESSION_HOST=0.0.0.0 \
    REGRESSION_PORT=8000

WORKDIR /app

# 先装依赖，利用层缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝工程（含 cases/ 回归用例、app/ 控制台、scripts/）
COPY . .

# 构建期预置一份样例库到镜像（运行时若挂载空卷，entrypoint 会再补建）
RUN python scripts/seed_dbs.py

RUN chmod +x /app/scripts/entrypoint.sh

EXPOSE 8000

ENTRYPOINT ["/app/scripts/entrypoint.sh"]
CMD ["gunicorn", "--worker-class", "gthread", "--workers", "1", "--threads", "8", "--bind", "0.0.0.0:8000", "app.server:app"]
