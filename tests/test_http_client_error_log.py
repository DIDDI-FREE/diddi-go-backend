"""Every outgoing httpx answer of 400 or more is logged with the start of its body."""

from __future__ import annotations

import httpx
import pytest

from app_base.core.observability.http_client import install_request_id_propagation

pytestmark = pytest.mark.unit


def _records(caplog):
    return [r for r in caplog.records if getattr(r, "event", None) == "http.client.error_response"]


def _client(answer: httpx.Response) -> httpx.AsyncClient:
    install_request_id_propagation()
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: answer), base_url="http://provider.test")


async def test_a_400_is_logged_with_status_path_and_the_provider_message(caplog) -> None:
    answer = httpx.Response(400, json={"error": "invalid recipient", "code": "BAD_NUMBER"})
    with caplog.at_level("INFO", logger="diddigo"):
        async with _client(answer) as client:
            await client.post("/v1/messages?secret=1", json={"to": "x"})

    [record] = _records(caplog)
    fields = record.diddi_attributes
    assert record.levelname == "WARNING"
    assert (fields["method"], fields["host"], fields["path"], fields["status_code"]) == (
        "POST", "provider.test", "/v1/messages", 400,
    )
    assert fields["response_body"] == {"error": "invalid recipient", "code": "BAD_NUMBER"}
    assert "secret=1" not in str(fields)  # the query string is never logged


async def test_secrets_phones_and_emails_in_the_body_are_hidden(caplog) -> None:
    answer = httpx.Response(
        422,
        json={"detail": "bad", "access_token": "abc", "phone": "+2250700000000", "note": "Bearer abc.def.ghi sent"},
    )
    with caplog.at_level("INFO", logger="diddigo"):
        async with _client(answer) as client:
            await client.get("/x")

    body = _records(caplog)[0].diddi_attributes["response_body"]
    assert body["detail"] == "bad"
    assert body["access_token"] == "[REDACTED]"
    assert body["phone"] == "[REDACTED]"
    assert "abc.def.ghi" not in body["note"]


async def test_a_text_body_is_redacted_and_cut(caplog) -> None:
    answer = httpx.Response(502, text="upstream said: Authorization: Bearer abc123 " + "x" * 5000)
    with caplog.at_level("INFO", logger="diddigo"):
        async with _client(answer) as client:
            await client.get("/x")

    [record] = _records(caplog)
    body = record.diddi_attributes["response_body"]
    assert record.levelname == "ERROR"
    assert "abc123" not in body
    assert len(body) <= 1003


async def test_a_404_is_info_and_a_success_is_not_logged(caplog) -> None:
    with caplog.at_level("INFO", logger="diddigo"):
        async with _client(httpx.Response(404, json={"detail": "nope"})) as client:
            await client.get("/x")
        async with _client(httpx.Response(200, json={"ok": True})) as client:
            await client.get("/x")

    [record] = _records(caplog)
    assert record.levelname == "INFO"


def test_the_sync_client_is_covered_too(caplog) -> None:
    install_request_id_propagation()
    transport = httpx.MockTransport(lambda _request: httpx.Response(400, json={"error": "bad"}))
    with (
        caplog.at_level("INFO", logger="diddigo"),
        httpx.Client(transport=transport, base_url="http://p.test") as client,
    ):
        client.get("/x")

    assert _records(caplog)[0].diddi_attributes["response_body"] == {"error": "bad"}


async def test_fcm_body_is_never_logged_because_it_repeats_the_device_token(caplog) -> None:
    answer = httpx.Response(404, json={"error": {"message": "private-device-token"}})
    install_request_id_propagation()
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: answer), base_url="https://fcm.googleapis.com")
    with caplog.at_level("INFO", logger="diddigo"):
        async with client:
            await client.post("/v1/projects/p/messages:send", json={})

    [record] = _records(caplog)
    assert "private-device-token" not in str(record.diddi_attributes)
    assert record.diddi_attributes["status_code"] == 404


async def test_validation_echo_of_what_we_sent_is_hidden(caplog) -> None:
    answer = httpx.Response(422, json={"detail": [{"loc": ["body", "name"], "msg": "bad", "input": "Kone Awa"}]})
    with caplog.at_level("INFO", logger="diddigo"):
        async with _client(answer) as client:
            await client.post("/x", json={"name": "Kone Awa"})

    assert "Kone Awa" not in str(_records(caplog)[0].diddi_attributes)


async def test_in_process_calls_to_our_own_app_are_not_logged(caplog) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    install_request_id_propagation()
    app = FastAPI()
    with caplog.at_level("INFO", logger="diddigo"):
        TestClient(app).get("/missing")

    assert _records(caplog) == []
