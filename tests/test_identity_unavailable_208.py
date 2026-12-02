"""Ticket 208: DiddiFreeID slow or down while reading the profile -> clear 503, never a 500."""

import httpx
import pytest

from app_base.core import identity
from app_base.core.errors import ApiError

pytestmark = pytest.mark.unit


class _FailingClient:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args) -> None:
        return None

    async def get(self, url, headers=None):
        raise self._exc


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectTimeout("timed out"),
        httpx.ReadTimeout("timed out"),
        httpx.ConnectError("refused"),
    ],
)
@pytest.mark.asyncio
async def test_profile_upstream_failure_is_a_clear_503(monkeypatch, exc) -> None:
    monkeypatch.setattr(
        type(identity.settings), "effective_identity_profile_url",
        property(lambda self: "https://id.example.test/v1/me"),
    )
    monkeypatch.setattr(identity.httpx, "AsyncClient", lambda **kwargs: _FailingClient(exc))
    logged: list[tuple[str, dict]] = []
    monkeypatch.setattr(identity, "log_event", lambda event, **fields: logged.append((event, fields)))

    with pytest.raises(ApiError) as excinfo:
        await identity.fetch_identity_profile("token")

    assert excinfo.value.status_code == 503
    assert excinfo.value.code == "IDENTITY_UNAVAILABLE"
    assert excinfo.value.details == {"upstream": "diddifreeid", "reason": type(exc).__name__}
    assert logged == [(
        "identity.profile.unavailable",
        {"level": "warning", "upstream": "diddifreeid", "host": "id.example.test",
         "error_type": type(exc).__name__},
    )]
