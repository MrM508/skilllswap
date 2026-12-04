FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PRODUCTION=1 TRUSTED_PROXIES=1 DATABASE_PATH=/data/skillswap.db
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd -m app && mkdir -p /data /app/static/uploads && chown -R app /data /app/static/uploads
USER app
VOLUME ["/data", "/app/static/uploads"]
EXPOSE 8000
# one worker unless REDIS_URL is set (rate limits live in memory)
CMD ["gunicorn", "-w", "1", "--threads", "8", "-b", "0.0.0.0:8000", "app:app"]
