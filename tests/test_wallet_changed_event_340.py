"""Live `wallet.changed` event for the driver (ticket 340, tester GO-12). No amount in the push."""

from app_base.modules.ride.presentation.websocket import manager
from tests.test_ride_flow import complete_ride


async def test_driver_is_told_when_the_wallet_moves(client, passenger, driver, monkeypatch) -> None:
    pushed = []

    async def capture(sockets, payload):
        pushed.append(payload)

    monkeypatch.setattr(manager, "_fan_out", capture)
    ride_id, fare = await complete_ride(client, passenger, driver)

    assert [e["reason"] for e in pushed if e["event"] == "wallet.changed"] == ["ride_completed"]

    pushed.clear()
    r = await client.post(f"/v1/payments/{ride_id}/confirm-cash", json={"amount_collected": fare}, headers=driver)
    assert r.status_code == 200, r.text

    events = [e for e in pushed if e["event"] == "wallet.changed"]
    assert [e["reason"] for e in events] == ["cash_confirmed"]
    assert set(events[0]) == {"event", "reason", "at"}  # no money in the push
