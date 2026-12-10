"""Geo activity batches for the DiddiMap heatmap (ticket 372)."""

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app_base.core.redis import create_redis_pool
from app_base.core.settings import settings
from app_base.modules.ride.application import geoactivity
from app_base.modules.ride.application.geoactivity import (
    DemandCounter,
    GeoActivityFlusher,
    build_batches,
    cell_for,
    demand_counter,
    window_start,
)
from app_base.modules.ride.infra.driver_location import RedisDriverLocationService
from app_base.modules.ride.infra.geoactivity_store import RedisGeoActivityStore
from app_base.shared_kernel.types import GeoPoint
from tests.test_ride_flow import complete_ride

ABIDJAN = (5.3364, -4.0267)
T0 = datetime(2026, 12, 9, 13, 0, 0, tzinfo=UTC)


class FakeStore:
    """In-memory sender. Several instances can share one `shared` dict, like the real Redis."""

    def __init__(self, shared=None, positions=None, fail_publish=False):
        self.shared = shared if shared is not None else {"demand": {}, "claimed": set()}
        self.positions = positions or []
        self.fail_publish = fail_publish
        self.published: list[str] = []

    async def push_demand(self, start, counts):
        bucket = self.shared["demand"].setdefault(start, {})
        for cell, count in counts.items():
            bucket[cell] = bucket.get(cell, 0) + count

    async def claim_window(self, start):
        if start in self.shared["claimed"]:
            return False
        self.shared["claimed"].add(start)
        return True

    async def read_demand(self, start):
        return dict(self.shared["demand"].get(start, {}))

    async def available_positions(self):
        return self.positions

    async def publish(self, payload):
        if self.fail_publish:
            raise ConnectionError("redis down")
        self.published.append(payload)


def test_window_is_aligned_on_the_window_size() -> None:
    assert window_start(T0 + timedelta(seconds=59, microseconds=5), 60) == T0
    assert window_start(T0 + timedelta(seconds=60), 60) == T0 + timedelta(minutes=1)


def test_cell_is_h3_resolution_9() -> None:
    cell = cell_for(*ABIDJAN)
    assert isinstance(cell, str) and cell.startswith("89")  # resolution 9 indexes start with 89


def test_counter_counts_per_cell_and_hands_over_only_closed_windows() -> None:
    counter = DemandCounter()
    counter.record(*ABIDJAN, now=T0, window_seconds=60)
    counter.record(*ABIDJAN, now=T0 + timedelta(seconds=30), window_seconds=60)
    counter.record(*ABIDJAN, now=T0 + timedelta(seconds=61), window_seconds=60)

    closed = counter.drain_before(T0 + timedelta(seconds=60))

    assert closed == {T0: {cell_for(*ABIDJAN): 2}}
    assert counter.drain_before(T0 + timedelta(seconds=60)) == {}  # nothing handed over twice
    assert counter.drain_before(T0 + timedelta(seconds=120)) == {T0 + timedelta(seconds=60): {cell_for(*ABIDJAN): 1}}


def test_batch_follows_the_contract_and_carries_no_identity_or_coordinates() -> None:
    cell = cell_for(*ABIDJAN)
    [payload] = build_batches(
        start=T0, window_seconds=60, demand={cell: 3}, supply={cell: 5}, request_id="geoactivity-abc", now=T0
    )
    envelope = json.loads(payload)

    assert envelope["event_type"] == "geo.activity.batch_reported"
    assert envelope["producer"] == "diddigo"
    assert envelope["aggregate_type"] == "geo_activity"
    assert envelope["aggregate_id"] == "diddigo:2026-12-09T13:00:00Z"
    assert envelope["request_id"] == "geoactivity-abc"
    assert envelope["data"] == {
        "window_start": "2026-12-09T13:00:00Z",
        "window_seconds": 60,
        "resolution": 9,
        "part": 1,
        "parts": 1,
        "items": [
            {"cell": cell, "kind": "demand", "metric": "counter", "subtype": "ride_requested", "count": 3},
            {"cell": cell, "kind": "supply", "metric": "gauge", "subtype": "driver_available", "count": 5},
        ],
    }
    for forbidden in ("lat", "lng", "latitude", "longitude", "user_id", "driver_id"):
        assert forbidden not in payload


def test_empty_window_sends_nothing() -> None:
    assert build_batches(start=T0, window_seconds=60, demand={}, supply={}, request_id="x", now=T0) == []


def test_big_window_is_split_in_parts_each_with_its_own_event_id(monkeypatch) -> None:
    demand = {f"cell{i:05d}": 1 for i in range(4500)}
    payloads = build_batches(start=T0, window_seconds=60, demand=demand, supply={}, request_id="x", now=T0)
    envelopes = [json.loads(p) for p in payloads]

    assert [e["data"]["part"] for e in envelopes] == [1, 2, 3]
    assert {e["data"]["parts"] for e in envelopes} == {3}
    assert len({e["event_id"] for e in envelopes}) == 3
    assert [len(e["data"]["items"]) for e in envelopes] == [2000, 2000, 500]
    assert all(len(p.encode()) <= 256 * 1024 for p in payloads)


async def test_tick_sends_the_closed_window_once_after_the_grace_delay() -> None:
    counter, store = DemandCounter(), FakeStore(positions=[ABIDJAN, ABIDJAN])
    flusher = GeoActivityFlusher(store, counter=counter, window_seconds=60, grace_seconds=5)
    counter.record(*ABIDJAN, now=T0 + timedelta(seconds=10), window_seconds=60)
    next_window = T0 + timedelta(seconds=60)

    await flusher.tick(next_window + timedelta(seconds=1), request_id="run-1")  # inside the grace delay
    assert store.published == []

    await flusher.tick(next_window + timedelta(seconds=6), request_id="run-2")
    await flusher.tick(next_window + timedelta(seconds=8), request_id="run-3")  # same window again

    [envelope] = [json.loads(p) for p in store.published]
    cell = cell_for(*ABIDJAN)
    assert envelope["data"]["window_start"] == "2026-12-09T13:00:00Z"
    assert envelope["data"]["items"] == [
        {"cell": cell, "kind": "demand", "metric": "counter", "subtype": "ride_requested", "count": 1},
        {"cell": cell, "kind": "supply", "metric": "gauge", "subtype": "driver_available", "count": 2},
    ]


async def test_two_instances_send_one_batch_with_the_counts_of_both() -> None:
    shared = {"demand": {}, "claimed": set()}
    a, b = FakeStore(shared), FakeStore(shared)
    counter_a, counter_b = DemandCounter(), DemandCounter()
    flusher_a = GeoActivityFlusher(a, counter=counter_a, window_seconds=60, grace_seconds=5)
    flusher_b = GeoActivityFlusher(b, counter=counter_b, window_seconds=60, grace_seconds=5)
    counter_a.record(*ABIDJAN, now=T0, window_seconds=60)
    counter_b.record(*ABIDJAN, now=T0 + timedelta(seconds=5), window_seconds=60)

    # The loop ticks every 2 s: each instance hands over its counts right after the window ends,
    # long before the grace delay is over and one of them sends.
    for second in (61, 63, 66):
        await flusher_a.tick(T0 + timedelta(seconds=second), request_id="a")
        await flusher_b.tick(T0 + timedelta(seconds=second), request_id="b")

    sent = [json.loads(p) for p in a.published + b.published]
    assert len(sent) == 1
    assert sent[0]["data"]["items"][0]["count"] == 2


async def test_empty_window_sends_nothing_and_logs_no_batch_sent(caplog) -> None:
    store = FakeStore()
    flusher = GeoActivityFlusher(store, counter=DemandCounter(), window_seconds=60, grace_seconds=5)

    with caplog.at_level("INFO", logger="diddigo"):
        await flusher.tick(T0 + timedelta(seconds=66), request_id="run")

    assert store.published == []
    assert "geo_activity.batch_sent" not in caplog.text


async def test_redis_down_drops_the_batch_and_never_raises(caplog) -> None:
    counter, store = DemandCounter(), FakeStore(fail_publish=True)
    flusher = GeoActivityFlusher(store, counter=counter, window_seconds=60, grace_seconds=5)
    counter.record(*ABIDJAN, now=T0, window_seconds=60)

    await flusher.tick(T0 + timedelta(seconds=66), request_id="run")  # must not raise

    assert store.published == []


async def test_recording_a_ride_is_off_by_default_and_never_raises() -> None:
    geoactivity.configure(enabled=False, window_seconds=60)
    demand_counter.drain_before(T0 + timedelta(days=36500))
    geoactivity.record_ride_requested(*ABIDJAN)
    assert demand_counter.drain_before(T0 + timedelta(days=36500)) == {}  # switched off

    geoactivity.configure(enabled=True, window_seconds=60)
    geoactivity.record_ride_requested(float("nan"), float("nan"))  # bad input: swallowed
    geoactivity.record_ride_requested(*ABIDJAN)
    assert sum(sum(c.values()) for c in demand_counter.drain_before(T0 + timedelta(days=36500)).values()) == 1
    geoactivity.configure(enabled=False, window_seconds=60)


async def test_ordering_a_ride_counts_one_request_on_the_pickup_cell(client, passenger, driver) -> None:
    geoactivity.configure(enabled=True, window_seconds=60)
    demand_counter.drain_before(T0 + timedelta(days=36500))

    await complete_ride(client, passenger, driver)

    counted = demand_counter.drain_before(T0 + timedelta(days=36500))
    geoactivity.configure(enabled=False, window_seconds=60)
    assert sum(sum(cells.values()) for cells in counted.values()) == 1


async def test_real_redis_claim_demand_hash_and_stream() -> None:
    redis = create_redis_pool(settings.redis_url)
    try:
        locations = RedisDriverLocationService(redis=redis)
        driver = uuid4()
        await locations.update_position(driver, GeoPoint(lat=ABIDJAN[0], lng=ABIDJAN[1]))
        await locations.set_available(driver, available=True)
        busy = uuid4()
        await locations.update_position(busy, GeoPoint(lat=ABIDJAN[0], lng=ABIDJAN[1]))  # present, not available

        store = RedisGeoActivityStore(
            state=redis, stream=redis, stream_name="diddigo.geoactivity.v1", locations=locations, send_timeout_seconds=2
        )
        counter = DemandCounter()
        counter.record(*ABIDJAN, now=T0, window_seconds=60)
        flusher = GeoActivityFlusher(store, counter=counter, window_seconds=60, grace_seconds=5)

        await flusher.tick(T0 + timedelta(seconds=66), request_id="run-real")
        await flusher.tick(T0 + timedelta(seconds=67), request_id="run-real")

        entries = await redis.xrange("diddigo.geoactivity.v1")
        assert len(entries) == 1
        envelope = json.loads(entries[0][1]["payload"])
        kinds = {(i["kind"], i["count"]) for i in envelope["data"]["items"]}
        assert kinds == {("demand", 1), ("supply", 1)}  # the busy driver is not counted
        assert str(driver) not in entries[0][1]["payload"]
    finally:
        await redis.aclose()
