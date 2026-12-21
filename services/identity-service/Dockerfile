FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
COPY db/bootstrap-requirements.txt ./bootstrap-requirements.txt
RUN pip install --no-cache-dir -r requirements.txt -r bootstrap-requirements.txt
COPY app ./app
COPY db ./db
COPY alembic.ini .
EXPOSE 8000
# Schema initialization uses the existing PostgreSQL owner; API uses identity_app.
CMD ["sh", "-ec", "POSTGRES_USER=\"$IDENTITY_MIGRATION_USER\" POSTGRES_PASSWORD=\"$IDENTITY_MIGRATION_PASSWORD\" alembic upgrade head; POSTGRES_USER=\"$IDENTITY_MIGRATION_USER\" POSTGRES_PASSWORD=\"$IDENTITY_MIGRATION_PASSWORD\" python -m db.bootstrap; exec uvicorn app.main:app --host 0.0.0.0 --port 8000"]
