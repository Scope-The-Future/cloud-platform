from __future__ import annotations

from fastapi.testclient import TestClient

from app import main
from app.api import routes


def test_internal_api_requires_token(monkeypatch) -> None:
    monkeypatch.setattr(routes, "INTERNAL_TOKEN", "secret")
    monkeypatch.setattr(routes, "DEV_MODE", False)
    with TestClient(main.app) as client:
        response = client.post("/internal/v1/timers/run")
    assert response.status_code == 401
    assert response.json()["error_code"] == "unauthorized"
