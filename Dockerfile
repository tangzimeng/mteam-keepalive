# 多站点保活控制台（amd64）
FROM mcr.microsoft.com/playwright/python:v1.65.3-noble-amd64

ENV PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    APP_ROOT=/app \
    PORT=8765 \
    TZ=Asia/Shanghai

# 官方镜像把 playwright 装在临时 venv 后删除，这里补装到系统 Python
RUN pip install --no-cache-dir playwright==1.65.3

WORKDIR /app
COPY app.py runner.py config.example.json schedules.example.json /app/
COPY web /app/web

RUN mkdir -p /app/config /app/logs/jobs /app/logs/captcha /app/config/profiles

VOLUME ["/app/config", "/app/logs"]
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:'+__import__('os').environ.get('PORT','8765')+'/api/state',timeout=4)"

CMD ["python", "/app/app.py"]
