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
f = ws.Frame(); f.hello.point_id = "p1"; f.hello.token = "t"; f.hello.protocol_version = 2
g = ws.Frame.FromString(f.SerializeToString())
assert g.WhichOneof("body") == "hello" and g.hello.point_id == "p1" and g.hello.protocol_version == 2

outbox = ws.Frame()
outbox.outbox_batch.batch_id = "batch-1"
event = outbox.outbox_batch.events.add()
event.event_id = "event-1"
event.type = "order.created"
event.occurred_at_unix_ms = 1
event.data.fields["test"].bool_value = True
round_trip = ws.Frame.FromString(outbox.SerializeToString())
assert round_trip.WhichOneof("body") == "outbox_batch"
assert round_trip.outbox_batch.events[0].data.fields["test"].bool_value

masterdata = ws.Frame()
masterdata.masterdata_batch.batch_id = "batch-2"
update = masterdata.masterdata_batch.updates.add()
update.update_id = 42
update.kind = "rights"
update.payload.fields["enabled"].bool_value = True
round_trip = ws.Frame.FromString(masterdata.SerializeToString())
assert round_trip.WhichOneof("body") == "masterdata_batch"
assert round_trip.masterdata_batch.updates[0].update_id == 42
assert not round_trip.masterdata_batch.updates[0].HasField("version")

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
menu = ws.Frame()
menu.menu_snapshot.request_id = "menu-1"
menu.menu_snapshot.point_id = "p1"
menu.menu_snapshot.version = 7
menu.menu_snapshot.payload.fields["accepts_online_orders"].bool_value = True
assert ws.Frame.FromString(menu.SerializeToString()).WhichOneof("body") == "menu_snapshot"

print("proto OK")
