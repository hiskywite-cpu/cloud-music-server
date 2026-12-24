FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

COPY app /app/app
COPY web /app/web
COPY run.py /app/run.py

VOLUME ["/app/data"]
EXPOSE 4533

# 容器内独立持久化配置与凭证（若挂载了 /app/config.json 也会保留）
CMD ["python", "run.py", "--host", "0.0.0.0", "--port", "4533"]
