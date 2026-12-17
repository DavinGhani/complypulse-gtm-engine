FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SQLITE_DB_PATH=/tmp/gtm_warehouse.db

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/
COPY sql/schema.sql ./sql/schema.sql

EXPOSE 8000

CMD ["sh", "-c", "uvicorn src.webhook.app:app --host 0.0.0.0 --port ${PORT:-8000}"]
