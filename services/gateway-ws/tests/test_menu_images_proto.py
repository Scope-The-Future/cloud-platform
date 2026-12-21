from __future__ import annotations

from app import gateway_ws_pb2 as ws


def test_chunked_image_messages_round_trip() -> None:
    start = ws.Frame()
    start.dish_image_upload_start.request_id = "4bd0d9de-6d1e-4a3e-9f5b-5d4f8c1a2b3c"
    start.dish_image_upload_start.dish_id = "22222222-2222-4222-8222-222222222222"
    start.dish_image_upload_start.image_key = "Точка 1_Борщ"
    start.dish_image_upload_start.content_type = "image/jpeg"
    start.dish_image_upload_start.total_size = 1024
    start.dish_image_upload_start.sha256 = "a" * 64
    parsed = ws.Frame.FromString(start.SerializeToString())
    assert parsed.WhichOneof("body") == "dish_image_upload_start"
    assert parsed.dish_image_upload_start.image_key == "Точка 1_Борщ"

    chunk = ws.Frame()
    chunk.dish_image_chunk.request_id = start.dish_image_upload_start.request_id
    chunk.dish_image_chunk.index = 7
    chunk.dish_image_chunk.data = b"\x89PNG\r\n\x1a\n"
    parsed_chunk = ws.Frame.FromString(chunk.SerializeToString())
    assert parsed_chunk.dish_image_chunk.index == 7
    assert parsed_chunk.dish_image_chunk.data == b"\x89PNG\r\n\x1a\n"

    complete = ws.Frame()
    complete.dish_image_upload_complete.request_id = chunk.dish_image_chunk.request_id
    assert (
        ws.Frame.FromString(complete.SerializeToString()).WhichOneof("body")
        == "dish_image_upload_complete"
    )

    result = ws.Frame()
    result.dish_image_upload_result.request_id = chunk.dish_image_chunk.request_id
    result.dish_image_upload_result.success = True
    result.dish_image_upload_result.asset_id = "55555555-5555-4555-8555-555555555555"
    result.dish_image_upload_result.size_bytes = 1024
    result.dish_image_upload_result.image_url = "https://storage.example/presigned"
    parsed_result = ws.Frame.FromString(result.SerializeToString())
    assert parsed_result.dish_image_upload_result.success
    assert parsed_result.dish_image_upload_result.size_bytes == 1024
    assert parsed_result.dish_image_upload_result.image_url.endswith("/presigned")
