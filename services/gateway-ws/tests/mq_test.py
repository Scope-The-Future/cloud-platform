"""Сквозная проверка RabbitMQ <-> шлюз <-> точка (Protobuf). Роль Fleet Sync играет этот скрипт.
pip install aio-pika websockets; ./scripts/gen_proto.sh
Шлюз:   DEV_MODE=1 RABBITMQ_HOST=localhost RABBITMQ_USER=... RABBITMQ_PASSWORD=... uvicorn app.main:app --port 8080
Затем:  RABBITMQ_USER=... RABBITMQ_PASSWORD=... python tests/mq_test.py
"""
import asyncio
import os
import sys
import uuid
from pathlib import Path

import aio_pika
import websockets

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import gateway_mq_pb2 as mq
from app import gateway_ws_pb2 as pb

WS_URL = os.getenv("WS_URL", "ws://localhost:8080/ws/v1")
POINT = os.getenv("TEST_POINT", "mq-test-point")
TOKEN = os.getenv("TEST_TOKEN", "dev")


def hello_bytes() -> bytes:
    f = pb.Frame()
    f.hello.point_id, f.hello.token, f.hello.protocol_version = POINT, TOKEN, 1
    return f.SerializeToString()


async def main():
    conn = await aio_pika.connect_robust(
        host=os.getenv("RABBITMQ_HOST", "localhost"), port=int(os.getenv("RABBITMQ_PORT", "5672")),
        login=os.environ["RABBITMQ_USER"], password=os.environ["RABBITMQ_PASSWORD"],
        virtualhost=os.getenv("RABBITMQ_VHOST", "/"))
    ch = await conn.channel()
    notify_ex = await ch.declare_exchange(
        os.getenv("MQ_NOTIFY_EXCHANGE", "fleet.notify"), aio_pika.ExchangeType.DIRECT, durable=True)
    events_ex = await ch.declare_exchange(
        os.getenv("MQ_EVENTS_EXCHANGE", "gateway.events"), aio_pika.ExchangeType.TOPIC, durable=True)
    # Never purge Fleet Sync's durable queue: use a disposable subscription for this test.
    ev_q = await ch.declare_queue("", exclusive=True, auto_delete=True)
    await ev_q.bind(events_ex, routing_key="#")

    async def event(rk: str, timeout: float = 8.0) -> mq.GatewayEvent:
        """Ждёт событие с ключом rk по нашей точке (чужие и лишние пропускает)."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while loop.time() < end:
            m = await ev_q.get(fail=False)
            if m is None:
                await asyncio.sleep(0.1)
                continue
            await m.ack()
            ev = mq.GatewayEvent.FromString(m.body)
            which = ev.WhichOneof("event")
            pid = getattr(getattr(ev, which), "point_id", None) if which else None
            if m.routing_key == rk and pid == POINT:
                return ev
        raise TimeoutError(f"нет события {rk}")

    async def send_notice(notice_id: str):
        n = mq.Notice(point_id=POINT, kind="master_data", version=1, notice_id=notice_id)
        await notify_ex.publish(
            aio_pika.Message(n.SerializeToString(), content_type="application/x-protobuf",
                             delivery_mode=aio_pika.DeliveryMode.PERSISTENT),
            routing_key=os.getenv("MQ_NOTIFY_KEY", "notify"))

    ws = await websockets.connect(WS_URL)
    await ws.send(hello_bytes())
    assert pb.Frame.FromString(await ws.recv()).WhichOneof("body") == "hello_ok"
    await event("point.online")
    print("OK: point.online пришёл в очередь событий")

    n1 = str(uuid.uuid4())
    await send_notice(n1)
    while True:
        got = pb.Frame.FromString(await asyncio.wait_for(ws.recv(), 8))
        if got.WhichOneof("body") == "update_available":
            break
    assert got.update_available.notice_id == n1, got
    res = (await event("notice.delivered")).notice_result
    assert res.notice_id == n1 and res.delivered
    print("OK: сигнал дошёл до точки, notice.delivered опубликован")

    f = pb.Frame()
    f.outbox_ready.count = 2
    await ws.send(f.SerializeToString())
    assert (await event("point.outbox_ready")).point_outbox_ready.count == 2
    print("OK: outbox_ready ушёл вверх")

    await ws.close()
    await event("point.offline")
    n2 = str(uuid.uuid4())
    await send_notice(n2)
    failed = (await event("notice.failed")).notice_result
    assert failed.notice_id == n2 and failed.reason == mq.FAIL_REASON_OFFLINE, failed
    print("OK: точка offline -> notice.failed, FAIL_REASON_OFFLINE")

    await notify_ex.publish(
        aio_pika.Message(b"\xff\xff"), routing_key=os.getenv("MQ_NOTIFY_KEY", "notify"))
    print("OK: битое сообщение отправлено (шлюз должен залогировать и отбросить, не упасть)")
    await conn.close()


asyncio.run(main())
