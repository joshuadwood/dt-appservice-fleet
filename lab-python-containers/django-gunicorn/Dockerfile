FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 APP_VARIANT=django-gunicorn
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
EXPOSE 8000
CMD ["sh","-c","exec gunicorn app:application -w 2 -b 0.0.0.0:${PORT:-8000} --access-logfile - --error-logfile -"]
