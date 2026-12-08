"""Place search without duplicates (ticket 325) and the live destination event (ticket 316)."""

from types import SimpleNamespace

import pytest

from app_base.modules.ride.application.place_search import drop_duplicate_places, normalize_label
from app_base.modules.ride.presentation.websocket import manager
from app_base.shared_kernel.types import GeoPoint


def place(label, lat=5.36, lng=-3.98):
    return SimpleNamespace(label=label, point=GeoPoint(lat=lat, lng=lng))


@pytest.mark.unit
def test_labels_compare_without_accents_case_or_punctuation() -> None:
    assert normalize_label("Nestlé  Cocody") == normalize_label("nestle, COCODY") == "nestle cocody"
    assert normalize_label("Lycée") == normalize_label("lycee")


@pytest.mark.unit
def test_same_name_close_together_is_listed_once_and_order_is_kept() -> None:
    results = [place("Nestle Cocody"), place("Pharmacie", 5.40), place("nestlé cocody", 5.3601)]

    assert [item.label for item in drop_duplicate_places(results)] == ["Nestle Cocody", "Pharmacie"]


@pytest.mark.unit
def test_same_name_far_apart_stays_twice() -> None:
    results = [place("Pharmacie Du Port", 5.30), place("Pharmacie du port", 5.40)]

    assert len(drop_duplicate_places(results)) == 2


@pytest.mark.unit
def test_different_names_are_never_merged() -> None:
    assert len(drop_duplicate_places([place("Lycée A"), place("Lycée B")])) == 2


async def test_search_route_drops_duplicates(client, passenger, monkeypatch) -> None:
    from app_base.main import app

    class Map:
        async def geocode(self, query, bias=None, limit=None):
            return [place("Nestle Cocody"), place("Nestle Cocody"), place("Cocody Danga", 5.37)]

    from app_base.core.deps import get_map_provider

    app.dependency_overrides[get_map_provider] = lambda: Map()
    try:
        response = await client.get("/v1/places/search", params={"q": "nestle"}, headers=passenger)
    finally:
        app.dependency_overrides.pop(get_map_provider, None)

    assert response.status_code == 200, response.text
    assert [item["label"] for item in response.json()] == ["Nestle Cocody", "Cocody Danga"]


async def test_destination_change_is_pushed_to_the_ride_subscribers(client, passenger, driver, monkeypatch) -> None:
    from tests.test_ride_flow import matched_ride

    pushed = []

    async def capture(ride_id, payload):
        pushed.append((ride_id, payload))

    monkeypatch.setattr(manager, "send_to_ride", capture)
    ride_id = await matched_ride(client, passenger, driver)
    pushed.clear()

    response = await client.patch(
        f"/v1/rides/{ride_id}/destination",
        json={"dropoff": {"lat": 5.30, "lng": -3.99, "address": "Port-Bouet"}},
        headers=passenger,
    )

    assert response.status_code == 200, response.text
    assert len(pushed) == 1
    event = pushed[0][1]
    assert event["event"] == "ride.destination_changed"
    assert event["ride_id"] == ride_id
    assert event["dropoff"] == {"lat": 5.30, "lng": -3.99, "address": "Port-Bouet"}
    assert "estimated_fare" not in event  # no money in the push: the app re-reads the ride
