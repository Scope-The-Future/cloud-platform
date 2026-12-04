#!/usr/bin/env bash
# Генерация *_pb2.py для локального запуска и тестов: pip install grpcio-tools protobuf
set -euo pipefail
cd "$(dirname "$0")/.."
python -m grpc_tools.protoc -I proto --python_out=app proto/gateway_ws.proto proto/gateway_mq.proto
echo "готово: app/gateway_ws_pb2.py, app/gateway_mq_pb2.py (в git не коммитим)"
