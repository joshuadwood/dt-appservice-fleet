FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 APP_VARIANT=fastapi-gunicorn
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
EXPOSE 8000
# 2 workers: proves the agent injects into forked children, not just the master
CMD ["sh","-c","exec gunicorn app:app -k uvicorn.workers.UvicornWorker -w 2 -b 0.0.0.0:${PORT:-8000} --access-logfile - --error-logfile -"]
