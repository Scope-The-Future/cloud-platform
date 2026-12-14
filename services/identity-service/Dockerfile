FROM python:3.11-slim AS runtime
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

# Migration/bootstrap tooling is packaged separately from the runtime image.
FROM runtime AS setup
COPY db ./db
COPY alembic.ini .
RUN pip install --no-cache-dir -r db/bootstrap-requirements.txt
CMD ["alembic", "upgrade", "head"]

# Preserve the runtime as the default target for existing build commands.
FROM runtime AS final
