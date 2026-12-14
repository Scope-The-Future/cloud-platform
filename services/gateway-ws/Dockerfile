FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1
COPY requirements.txt .
# grpcio-tools нужен только для protoc; ставим вместе с requirements, чтобы версия protobuf была одна
RUN pip install --no-cache-dir -r requirements.txt grpcio-tools
COPY proto/ proto/
COPY app/ app/
COPY migrations/ migrations/
COPY alembic.ini .
RUN python -m grpc_tools.protoc -I proto --python_out=app proto/gateway_ws.proto proto/gateway_mq.proto \
    && pip uninstall -y grpcio-tools grpcio
RUN useradd -r app
USER app
EXPOSE 8080
# один воркер: реестр соединений в памяти; кадры > 64 КБ не нужны
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8080 --workers 1 --ws-max-size 65536 --proxy-headers --forwarded-allow-ips=${FORWARDED_ALLOW_IPS:-172.31.250.0/24}"]
