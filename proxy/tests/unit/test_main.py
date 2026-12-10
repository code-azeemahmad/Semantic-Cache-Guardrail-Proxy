from fastapi.testclient import TestClient

from gateway.main import create_app


def test_healthz_returns_200_ok() -> None:
    client = TestClient(create_app())

    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_healthz_needs_no_auth_header() -> None:
    client = TestClient(create_app())

    assert client.get("/healthz", headers={}).status_code == 200


def test_unknown_route_is_404() -> None:
    client = TestClient(create_app())

    assert client.get("/nope").status_code == 404
