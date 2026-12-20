from app import gateway_ws_pb2 as ws


def test_business_request_and_response_round_trip() -> None:
    frame = ws.Frame()
    frame.place_online_order.request_id = "r1"
    frame.place_online_order.guest_id = "guest-1"
    frame.place_online_order.idempotency_key = "order-1"
    frame.place_online_order.point_id = "point-1"
    frame.place_online_order.order.fields["point_id"].string_value = "point-1"

    parsed = ws.Frame.FromString(frame.SerializeToString())
    assert parsed.WhichOneof("body") == "place_online_order"
    assert parsed.place_online_order.request_id == "r1"

    response = ws.Frame()
    response.business_response.request_id = "r1"
    response.business_response.operation = "place_online_order"
    response.business_response.success = True
    response.business_response.payload.fields["id"].string_value = "order-1"
    parsed_response = ws.Frame.FromString(response.SerializeToString())
    assert parsed_response.business_response.success
    assert parsed_response.business_response.payload.fields["id"].string_value == "order-1"
