"""Проверка схемы без сети и брокера. Нужны сгенерированные модули: ./scripts/gen_proto.sh
python tests/test_proto.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import gateway_mq_pb2 as mq
from app import gateway_ws_pb2 as ws

# байтовые примеры из fleet_sync_events.md (п. 8) — для сверки со стороной .NET
f = ws.Frame(); f.ping.SetInParent()
assert f.SerializeToString().hex() == "1a00"
f = ws.Frame(); f.pong.SetInParent()
assert f.SerializeToString().hex() == "2200"
f = ws.Frame(); f.outbox_ready.count = 3
assert f.SerializeToString().hex() == "2a020803"

# round-trip и выбор варианта oneof
f = ws.Frame(); f.hello.point_id = "p1"; f.hello.token = "t"; f.hello.protocol_version = 1
g = ws.Frame.FromString(f.SerializeToString())
assert g.WhichOneof("body") == "hello" and g.hello.point_id == "p1" and g.hello.protocol_version == 1

# optional version: отсутствие отличается от 0
u = ws.Frame(); u.update_available.kind = "master_data"; u.update_available.notice_id = "n"
assert not ws.Frame.FromString(u.SerializeToString()).update_available.HasField("version")
u.update_available.version = 0
assert ws.Frame.FromString(u.SerializeToString()).update_available.HasField("version")

# пустой кадр и неизвестное поле — не ошибка, вариант не выбран
assert ws.Frame.FromString(b"").WhichOneof("body") is None
assert ws.Frame.FromString(b"\x78\x01").WhichOneof("body") is None   # поле 15 (будущее)

# мусор должен давать DecodeError (шлюз отвечает BAD_MESSAGE)
from google.protobuf.message import DecodeError
try:
    ws.Frame.FromString(b"\xff\xff"); raise SystemExit("ожидался DecodeError")
except DecodeError:
    pass

# MQ
n = mq.Notice(point_id="p", kind="rights", notice_id="n1")
m = mq.Notice.FromString(n.SerializeToString())
assert m.point_id == "p" and not m.HasField("version")
e = mq.GatewayEvent(gateway_id="gw"); e.gateway_started.SetInParent()
assert mq.GatewayEvent.FromString(e.SerializeToString()).WhichOneof("event") == "gateway_started"
print("proto OK")
