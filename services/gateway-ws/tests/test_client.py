"""Проверка шлюза живьём (Protobuf). pip install websockets httpx; ./scripts/gen_proto.sh
Запуск шлюза:  DEV_MODE=1 HEARTBEAT_SEC=5 uvicorn app.main:app --port 8080
Затем:         HEARTBEAT_SEC=5 python tests/test_client.py
"""
import asyncio
import os
import sys
from pathlib import Path

import httpx

try:
    import websockets
except ModuleNotFoundError:  # live-скрипт: пакет нужен только при запуске, не при discover
    websockets = None

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import gateway_ws_pb2 as pb

URL = os.getenv("WS_URL", "ws://localhost:8080/ws/v1")
HTTP = os.getenv("HTTP_URL", "http://localhost:8080")
HB = int(os.getenv("HEARTBEAT_SEC", "30"))


def hello(point_id: str, token: str, version: int = 2) -> bytes:
    f = pb.Frame()
    f.hello.point_id, f.hello.token, f.hello.protocol_version = point_id, token, version
    return f.SerializeToString()


def parse(data: bytes) -> pb.Frame:
    return pb.Frame.FromString(data)


def ping_bytes() -> bytes:
    f = pb.Frame()
    f.ping.SetInParent()
    return f.SerializeToString()


def pong_bytes() -> bytes:
    f = pb.Frame()
    f.pong.SetInParent()
    return f.SerializeToString()


async def connect(point_id: str, token: str, version: int = 2):
    ws = await websockets.connect(URL)
    await ws.send(hello(point_id, token, version))
    return ws, parse(await ws.recv())


async def recv(ws, timeout: float = 5.0) -> pb.Frame:
    """Следующий кадр; heartbeat-ping шлюза пропускаем, отвечая pong."""
    while True:
        f = parse(await asyncio.wait_for(ws.recv(), timeout))
        if f.WhichOneof("body") == "ping":
            await ws.send(pong_bytes())
            continue
        return f


async def main():
    if websockets is None:
        raise SystemExit("нужен пакет websockets: pip install websockets")
    ws, r = await connect("point-1", "wrong")
    assert r.error.code == pb.ERROR_CODE_AUTH_FAILED, r
    print("OK: плохой токен -> AUTH_FAILED")

    ws, r = await connect("point-1", "dev", version=99)
    assert r.error.code == pb.ERROR_CODE_UNSUPPORTED_VERSION, r
    print("OK: чужая версия протокола -> UNSUPPORTED_VERSION")

    ws, r = await connect("point-1", "dev")
    assert r.WhichOneof("body") == "hello_ok" and r.hello_ok.heartbeat_sec > 0, r
    print("OK: hello_ok, heartbeat_sec =", r.hello_ok.heartbeat_sec)

    await ws.send(ping_bytes())
    assert (await recv(ws)).WhichOneof("body") == "pong"
    print("OK: ping -> pong")

    f = pb.Frame()
    f.outbox_ready.count = 3
    await ws.send(f.SerializeToString())          # ответа нет; событие уходит вверх

    await ws.send(b"\xff\xff")
    assert (await recv(ws)).error.code == pb.ERROR_CODE_BAD_MESSAGE
    await ws.send("текстовый кадр")
    assert (await recv(ws)).error.code == pb.ERROR_CODE_BAD_MESSAGE
    print("OK: мусор и текстовый кадр -> BAD_MESSAGE, соединение живо")

    async with httpx.AsyncClient() as c:
        resp = await c.post(f"{HTTP}/internal/notify", json={
            "point_id": "point-1", "kind": "master_data", "version": 7, "notice_id": "n1"})
        print("notify ->", resp.json())
    u = (await recv(ws)).update_available
    assert u.kind == "master_data" and u.version == 7 and u.notice_id == "n1", u
    print("OK: update_available получен")

    ws2, r2 = await connect("point-1", "dev")     # вытеснение старого соединения
    assert r2.WhichOneof("body") == "hello_ok"
    try:
        await asyncio.wait_for(ws.recv(), 3)
    except websockets.ConnectionClosed as e:
        print("OK: старое соединение закрыто, код", e.rcvd.code if e.rcvd else None)

    print(f"ждём heartbeat-ping (до {HB + 10} с)...")
    f = parse(await asyncio.wait_for(ws2.recv(), HB + 10))
    assert f.WhichOneof("body") == "ping", f
    await ws2.send(pong_bytes())
    print("OK: heartbeat ping/pong")


if __name__ == "__main__":
    asyncio.run(main())
