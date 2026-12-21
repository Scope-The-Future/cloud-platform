FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
COPY db/bootstrap-requirements.txt ./bootstrap-requirements.txt
RUN pip install --no-cache-dir -r requirements.txt -r bootstrap-requirements.txt
COPY app ./app
COPY db ./db
COPY alembic.ini .
EXPOSE 8000
# Migrations and bootstrap use the privileged deployment DSN; API uses DATABASE_URL.
CMD ["sh", "-ec", "DATABASE_URL_FILE=\"$IDENTITY_MIGRATION_DATABASE_URL_FILE\" alembic upgrade head; DATABASE_URL_FILE=\"$IDENTITY_MIGRATION_DATABASE_URL_FILE\" python -m db.bootstrap; exec uvicorn app.main:app --host 0.0.0.0 --port 8000"]
