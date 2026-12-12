"""Request bodies over 256 KB are refused with 413 `request_too_large` in the OpenAI error
shape (docs/api.md section 4), whether the size is declared up front or only known while the
body streams in (api/body_limit.py)."""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from gateway.api.body_limit import MAX_BODY_BYTES
from gateway.config import Settings
from gateway.main import create_app
from tests.fakes.auth import TEST_ADMIN_TOKEN, make_authenticator
from tests.fakes.ratelimit import make_rate_gate

CHAT = "/v1/chat/completions"


@pytest.fixture
def http() -> Iterator[TestClient]:
    settings = Settings(_env_file=None, admin_token=TEST_ADMIN_TOKEN)  # type: ignore[call-arg]
    app = create_app(settings, authenticator=make_authenticator(), rate_gate=make_rate_gate())
    with TestClient(app) as client:
        yield client


def body_of(size: int) -> bytes:
    """A JSON object of exactly `size` bytes."""
    shell = b'{"pad":""}'
    return shell[:-2] + b"x" * (size - len(shell)) + shell[-2:]


def assert_too_large(response: Response) -> None:
    assert response.status_code == 413
    error = response.json()["error"]
    assert error["code"] == "request_too_large"
    assert error["type"] == "invalid_request_error"
    assert response.headers.get("x-request-id")


def test_the_cap_is_256_kb() -> None:
    assert MAX_BODY_BYTES == 256 * 1024


def test_a_declared_length_over_the_cap_is_413(http: TestClient) -> None:
    response = http.post(
        CHAT, content=body_of(MAX_BODY_BYTES + 1), headers={"Content-Type": "application/json"}
    )

    assert_too_large(response)


def test_a_streamed_body_over_the_cap_is_413(http: TestClient) -> None:
    data = body_of(MAX_BODY_BYTES + 1)

    def chunks() -> Iterator[bytes]:  # no Content-Length: chunked transfer
        for start in range(0, len(data), 16 * 1024):
            yield data[start : start + 16 * 1024]

    response = http.post(CHAT, content=chunks(), headers={"Content-Type": "application/json"})

    assert_too_large(response)


@pytest.mark.parametrize("path", [CHAT, "/admin/tenants"])
def test_a_body_of_exactly_the_cap_is_read(http: TestClient, path: str) -> None:
    response = http.post(
        path, content=body_of(MAX_BODY_BYTES), headers={"Content-Type": "application/json"}
    )

    assert response.status_code != 413  # read and judged by the route (401: no credentials)


def test_the_413_does_not_echo_the_body(http: TestClient) -> None:
    response = http.post(
        CHAT, content=body_of(MAX_BODY_BYTES + 1), headers={"Content-Type": "application/json"}
    )

    assert "xxxx" not in response.text
