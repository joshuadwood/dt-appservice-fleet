FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 APP_VARIANT=streamlit
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
EXPOSE 8000
CMD ["sh","-c","exec streamlit run app.py --server.port=${PORT:-8000} --server.address=0.0.0.0 --server.headless=true --browser.gatherUsageStats=false"]
