"""Прогон реального обработчика шлюза и RabbitMQ-моста без сети, FastAPI и брокера:
внешние библиотеки заменены заглушками. Нужны сгенерированные модули: ./scripts/gen_proto.sh
Запуск: python tests/test_offline.py"""
import asyncio
import hashlib
import json
import os
import sys
import types
from datetime import datetime, timezone

os.environ.update(DEV_MODE="0", INTERNAL_TOKEN="x", HEARTBEAT_SEC="1000", RABBITMQ_HOST="")
os.environ["TOKENS_JSON"] = json.dumps({"p1": hashlib.sha256(b"good").hexdigest()})
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ---------- заглушки внешних библиотек ----------
class WSD(Exception):
    pass


def _stub(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    sys.modules[name] = m


class _App:
    def __init__(self, *a, **k): pass
    def _deco(self, *a, **k): return lambda f: f
    def include_router(self, *a, **k): pass
    websocket = post = get = exception_handler = _deco


class _Router:
    def _deco(self, *a, **k): return lambda f: f
    post = get = _deco


class _ValidationError(Exception):
    pass


def _field_validator(*a, **k):
    return lambda fn: fn


_stub("fastapi", Depends=lambda *a, **k: None, FastAPI=_App, Header=lambda **k: None,
      HTTPException=Exception, WebSocket=object, WebSocketDisconnect=WSD,
      APIRouter=_Router, Request=object)
_stub("fastapi.responses", JSONResponse=object)
_stub("httpx", AsyncClient=object)
_stub("pydantic", BaseModel=object, Field=lambda *a, **k: None, ConfigDict=lambda **k: k,
      IPvAnyAddress=str, ValidationError=_ValidationError, field_validator=_field_validator)
_stub("aio_pika", DeliveryMode=types.SimpleNamespace(PERSISTENT=2),
      ExchangeType=types.SimpleNamespace(TOPIC="topic", DIRECT="direct"),
      Message=lambda body, **kw: types.SimpleNamespace(body=body, **kw))

from app import gateway_mq_pb2 as mq_pb  # noqa: E402
from app import gateway_ws_pb2 as ws_pb  # noqa: E402
from app import main  # noqa: E402
from app import mq as mqmod  # noqa: E402

DISCONNECT = object()


class FakeWS:
    def __init__(self):
        self.q, self.sent, self.closed = asyncio.Queue(), [], None
        self.client = types.SimpleNamespace(host="10.8.0.5")

    def push(self, item): self.q.put_nowait(item)
    async def accept(self): pass

    async def receive_bytes(self):
        item = await self.q.get()
        if item is DISCONNECT:
            raise WSD()
        if isinstance(item, str):
            raise KeyError("bytes")          # текстовый кадр: в сообщении нет ключа bytes
        return item

    async def send_bytes(self, b): self.sent.append(b)

    async def close(self, code=1000, reason=""):
        self.closed = code
        self.q.put_nowait(DISCONNECT)


class FakeMq:
    enabled, status = False, "off"

    def __init__(self): self.events = []

    async def publish_event(self, ev):
        self.events.append(ev)
        return True


def hello(pid, token, version=2) -> bytes:
    f = ws_pb.Frame()
    f.hello.point_id, f.hello.token, f.hello.protocol_version = pid, token, version
    return f.SerializeToString()


def simple(name) -> bytes:
    f = ws_pb.Frame()
    getattr(f, name).SetInParent()
    return f.SerializeToString()


def last(ws) -> "ws_pb.Frame":
    return ws_pb.Frame.FromString(ws.sent[-1])


async def tick(): await asyncio.sleep(0.05)


async def handler_tests():
    fake = FakeMq()
    main.mq = fake
    kinds = lambda: [e.WhichOneof("event") for e in fake.events]

    for first, code in ((hello("p1", "bad"), ws_pb.ERROR_CODE_AUTH_FAILED),
                        (hello("p1", "good", version=3), ws_pb.ERROR_CODE_UNSUPPORTED_VERSION),
                        (hello("", "good"), ws_pb.ERROR_CODE_AUTH_FAILED),
                        (hello("p-unknown", "good"), ws_pb.ERROR_CODE_AUTH_FAILED),
                        (simple("ping"), ws_pb.ERROR_CODE_BAD_MESSAGE),
                        (b"\xff\xff", ws_pb.ERROR_CODE_BAD_MESSAGE),
                        ("текст", ws_pb.ERROR_CODE_BAD_MESSAGE)):
        ws = FakeWS()
        ws.push(first)
        await main.ws_endpoint(ws)
        assert last(ws).error.code == code and ws.closed == 1008, (first, last(ws))
    assert not main.connections and not fake.events
    print("OK: рукопожатие — все отказы дают нужный ErrorCode и закрытие 1008")

    # Protocol v1 is still accepted for local-app, but v2-only frames are not sent.
    ws = FakeWS()
    ws.push(hello("p1", "good", version=1))
    task = asyncio.create_task(main.ws_endpoint(ws))
    await tick()
    assert ws_pb.Frame.FromString(ws.sent[0]).WhichOneof("body") == "hello_ok"
    assert main.connections["p1"].protocol_version == 1
    sent_before = len(ws.sent)
    try:
        await main.send_masterdata_batch("p1", [])
    except ConnectionError:
        pass
    else:
        raise AssertionError("protocol v1 must not receive MasterdataBatch")
    assert len(ws.sent) == sent_before
    ws.push(DISCONNECT); await tick()
    assert task.done() and not main.connections
    fake.events.clear()
    print("OK: protocol v1 подключается, v2-кадры ему не отправляются")

    ws = FakeWS()
    ws.push(hello("p1", "good"))
    task = asyncio.create_task(main.ws_endpoint(ws))
    await tick()
    ok = ws_pb.Frame.FromString(ws.sent[0])
    assert ok.WhichOneof("body") == "hello_ok" and ok.hello_ok.heartbeat_sec == 1000
    assert kinds() == ["point_online"] and fake.events[0].point_online.point_id == "p1"
    assert fake.events[0].gateway_id and "p1" in main.connections

    ws.push(simple("ping")); await tick()
    assert last(ws).WhichOneof("body") == "pong"
    ws.push(simple("pong")); await tick()                       # pong ответа не требует
    n = len(ws.sent)
    f = ws_pb.Frame(); f.outbox_ready.count = 2
    ws.push(f.SerializeToString()); await tick()
    assert kinds()[-1] == "point_outbox_ready" and fake.events[-1].point_outbox_ready.count == 2
    for bad in (b"\xff\xff", "текст", b""):                      # мусор, текст, пустой кадр
        ws.push(bad); await tick()
        assert last(ws).error.code == ws_pb.ERROR_CODE_BAD_MESSAGE, bad
    assert not task.done()                                        # соединение пережило плохие кадры

    update = types.SimpleNamespace(
        update_id=88,
        kind="rights",
        priority=0,
        version=3,
        created_at=datetime.now(timezone.utc),
        payload={"enabled": True},
    )
    delivery = asyncio.create_task(main.send_masterdata_batch("p1", [update]))
    await tick()
    sent_batch = last(ws).masterdata_batch
    assert sent_batch.updates[0].update_id == 88 and sent_batch.updates[0].payload.fields["enabled"].bool_value
    ack = ws_pb.Frame()
    ack.masterdata_batch_ack.batch_id = sent_batch.batch_id
    result = ack.masterdata_batch_ack.results.add()
    result.update_id = 88
    result.status = ws_pb.MASTERDATA_UPDATE_STATUS_APPLIED
    ws.push(ack.SerializeToString())
    await tick()
    assert await delivery == {88: ("applied", None)}

    assert await main.deliver_notice("p1", "master_data", 5, "n1") == {"delivered": True}
    u = last(ws).update_available
    assert (u.kind, u.version, u.notice_id) == ("master_data", 5, "n1") and u.HasField("version")
    await main.deliver_notice("p1", "rights", None, "n2")
    assert not last(ws).update_available.HasField("version")

    ws.push(DISCONNECT); await tick()
    assert task.done() and kinds()[-1] == "point_offline" and not main.connections
    assert await main.deliver_notice("p1", "k", None, "n3") == {"delivered": False, "reason": "offline"}
    print("OK: сессия — protobuf updates + ack, ping/pong, outbox_ready, update_available, offline")

    fake.events.clear()
    a, b = FakeWS(), FakeWS()
    a.push(hello("p1", "good")); ta = asyncio.create_task(main.ws_endpoint(a)); await tick()
    b.push(hello("p1", "good")); tb = asyncio.create_task(main.ws_endpoint(b)); await tick()
    assert a.closed == main.CLOSE_REPLACED and ta.done() and main.connections["p1"].ws is b
    assert kinds() == ["point_online", "point_online"], kinds()   # offline старого не отправлен
    b.push(DISCONNECT); await tick()
    assert kinds() == ["point_online", "point_online", "point_offline"] and not main.connections
    print("OK: вытеснение — старое закрыто кодом 4000, ложного offline нет")

    class Down:                                                  # брокер недоступен, HTTP-хука нет
        enabled, status = True, "connecting"
        async def publish_event(self, ev): return False
    main.mq = Down()
    await main.emit(main.online_event("p1"))                      # не должно падать
    print("OK: брокер недоступен — emit не падает")


async def protobuf_outbox_test():
    class EventRequest:
        def __init__(self, *, event_id, type, occurred_at, data):
            self.event_id = event_id
            self.type = type
            self.occurred_at = occurred_at
            self.data = data

    class OutboxRequest:
        def __init__(self, *, point_id, events):
            self.point_id = point_id
            self.events = events

    class FleetService:
        async def receive_outbox(self, request, authorization, source_ip):
            assert authorization == "Bearer point-token"
            assert str(source_ip) == "10.8.0.5"
            assert request.events[0].data == {"test": True}
            return [types.SimpleNamespace(
                event_id=request.events[0].event_id,
                status="accepted",
                error_code=None,
            )]

    main.OutboxEventRequest = EventRequest
    main.OutboxRequest = OutboxRequest
    main.app.state = types.SimpleNamespace(fleet_service=FleetService())

    point_id = "a7a5a58e-08d1-4b79-9f4f-c2024b09a9fd"
    event_id = "b7a5a58e-08d1-4b79-9f4f-c2024b09a9fd"
    ws = FakeWS()
    conn = main.Conn(ws=ws, point_id=point_id, token="point-token")
    frame = ws_pb.Frame()
    frame.outbox_batch.batch_id = "batch-1"
    event = frame.outbox_batch.events.add()
    event.event_id = event_id
    event.type = "order.created"
    event.occurred_at_unix_ms = 1
    event.data.fields["test"].bool_value = True

    await main._receive_outbox_batch(conn, frame.outbox_batch)

    ack = last(ws).outbox_batch_ack
    assert ack.batch_id == "batch-1" and not ack.retryable
    assert ack.results[0].event_id == event_id
    assert ack.results[0].status == ws_pb.OUTBOX_EVENT_STATUS_ACCEPTED
    print("OK: protobuf outbox event is authenticated, accepted, and acknowledged")


class Ex:
    def __init__(self): self.out = []
    async def publish(self, msg, routing_key): self.out.append((routing_key, msg))


class Msg:
    def __init__(self, body): self.body, self.outcome = body, None

    def process(self, requeue):
        m = self

        class CM:
            async def __aenter__(s): return None
            async def __aexit__(s, et, ev, tb):
                m.outcome = "reject" if et else "ack"
                return False
        return CM()


async def mq_tests():
    ex = Ex()

    async def deliver(pid, kind, ver, nid):
        return {"delivered": pid == "p1", "reason": None if pid == "p1" else "offline"}

    q = mqmod.Mq(deliver, "gw1")
    q._events_ex = ex
    assert q.status == "off" or q.status == "connected"

    def event_of(i): return mq_pb.GatewayEvent.FromString(ex.out[i][1].body)

    n = mq_pb.Notice(point_id="p1", kind="k", version=3, notice_id="n1")
    m = Msg(n.SerializeToString()); await q._on_notify(m)
    ev = event_of(-1)
    assert m.outcome == "ack" and ex.out[-1][0] == "notice.delivered" and ev.notice_result.delivered
    assert ev.notice_result.version == 3 and ev.gateway_id == "gw1" and ev.ts_unix_ms > 0
    assert ex.out[-1][1].content_type == "application/x-protobuf"

    m = Msg(mq_pb.Notice(point_id="p2", kind="k", notice_id="n2").SerializeToString()); await q._on_notify(m)
    r = event_of(-1).notice_result
    assert ex.out[-1][0] == "notice.failed" and r.reason == mq_pb.FAIL_REASON_OFFLINE
    assert not r.HasField("version")

    count = len(ex.out)
    for bad in (b"junk", b"\xff\xff", b"", mq_pb.Notice(point_id="p").SerializeToString()):
        m = Msg(bad); await q._on_notify(m)
        assert m.outcome == "ack" and len(ex.out) == count, bad   # отброшено без событий и без падения

    async def boom(*a): raise RuntimeError("x")
    q._deliver = boom
    m = Msg(mq_pb.Notice(point_id="p1", kind="k", notice_id="n9").SerializeToString()); await q._on_notify(m)
    assert ex.out[-1][0] == "notice.failed" and event_of(-1).notice_result.reason == mq_pb.FAIL_REASON_INTERNAL_ERROR

    keys = {}
    for field in ("point_online", "point_offline", "point_outbox_ready", "gateway_started"):
        e = mq_pb.GatewayEvent(); getattr(e, field).SetInParent(); keys[field] = mqmod.routing_key(e)
    assert keys == {"point_online": "point.online", "point_offline": "point.offline",
                    "point_outbox_ready": "point.outbox_ready", "gateway_started": "gateway.started"}
    q._events_ex = None
    assert await q.publish_event(mq_pb.GatewayEvent()) is False   # -> запасной HTTP-путь
    print("OK: mq — Notice/GatewayEvent, ack/reject, ключи маршрутизации, битые сообщения")


asyncio.run(handler_tests())
asyncio.run(protobuf_outbox_test())
asyncio.run(mq_tests())
print("offline OK")
