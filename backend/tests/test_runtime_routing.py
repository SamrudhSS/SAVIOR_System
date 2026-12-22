import asyncio
import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core import config
from app.core.database import Base
from app.core.phone import normalize_phone
from app.core.websocket import ConnectionManager
from app.models.emergency import Emergency
from app.models.station import Station
from app.services import station_service, routing_service


def test_multi_service_ranking_preserves_each_service_and_route_direction(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        for i in range(8):
            db.add(Station(name=f"Medical {i}", type="medical", address="Test", phone="0836-2233517", latitude=15.3, longitude=75.1))
        db.add(Station(name="Fire", type="fire", address="Test", phone="0836-2322555", latitude=15.4, longitude=75.2))
        db.add(Station(name="No phone", type="police", address="Test", phone="", latitude=15.3, longitude=75.1))
        db.commit()
        calls = []

        async def route(*coordinates):
            calls.append(coordinates)
            return {"distance_meters": 1000, "duration_seconds": 60 if coordinates[0] == 15.3 else 120,
                    "encoded_polyline": "", "route_source": "haversine", "estimated": True}

        monkeypatch.setattr(station_service, "compute_route", route)
        rankings = asyncio.run(station_service.rank_stations(db, 15.5, 75.3, "Fire, Medical, Police", limit=5))
        assert len(rankings) == 6
        assert {r["station"].type for r in rankings} == {"medical", "fire"}
        assert all(c[2:] == (15.5, 75.3) for c in calls)
        assert all(r["estimated"] for r in rankings)
    engine.dispose()


@pytest.mark.parametrize("value,expected", [("0836-2233517", "+918362233517"),
    ("9999999999", "+919999999999"), ("+14155552671", "+14155552671"),
    ("+08362233517", None), ("", None), ("unknown", None)])
def test_phone_formats(value, expected):
    assert normalize_phone(value) == expected


def test_request_rate_limit_is_bounded_and_expires():
    from app.core.rate_limit import RequestLimiter
    limiter = RequestLimiter(limit=2)
    assert limiter.allow("fixture", now=0)
    assert limiter.allow("fixture", now=1)
    assert not limiter.allow("fixture", now=2)
    assert limiter.allow("fixture", now=61)
    for index in range(5000):
        limiter.allow(str(index), now=62)
    assert len(limiter.clients) == 4096


def test_credential_scan_rejects_sentinel_without_matching_placeholders():
    from tools.secret_scan import suspicious
    assert suspicious("Bearer " + "z" * 40)
    assert not suspicious("Bearer YOUR_" + "PLACEHOLDER" * 4)


def test_unknown_service_does_not_log_untrusted_caller_text(monkeypatch, caplog):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sentinel = "private-caller-sentinel"
    with sessionmaker(bind=engine)() as db:
        assert asyncio.run(station_service.rank_stations(db, 15.3, 75.1, sentinel)) == []
    assert sentinel not in caplog.text
    engine.dispose()


def test_parallel_edge_eta_and_geometry_match_selected_fast_edge(monkeypatch):
    import networkx as nx
    import osmnx as ox
    from shapely.geometry import LineString
    graph = nx.MultiDiGraph()
    graph.add_node(1, x=75.1, y=15.1)
    graph.add_node(2, x=75.2, y=15.2)
    graph.add_edge(1, 2, key=0, travel_time=100, length=900)
    graph.add_edge(1, 2, key=7, travel_time=20, length=300,
                   geometry=LineString([(75.2, 15.2), (75.15, 15.18), (75.1, 15.1)]))
    monkeypatch.setattr(routing_service, "_load_graph", lambda: graph)
    monkeypatch.setattr(routing_service, "_projected_lookup_graph", lambda _: None)
    monkeypatch.setattr(ox.distance, "nearest_nodes", lambda _, x, y: 1 if x == 75.1 else 2)
    route = routing_service._compute_route_sync(15.1, 75.1, 15.2, 75.2)
    assert route["duration_seconds"] == 20 and route["distance_meters"] == 300
    assert routing_service.decode_polyline_to_coords(route["encoded_polyline"]) == [(15.1, 75.1), (15.18, 75.15), (15.2, 75.2)]


def test_websocket_serializes_dates_and_bounds_slow_client():
    class Client:
        def __init__(self, slow=False):
            self.slow = slow
            self.messages = []

        async def accept(self, subprotocol=None):
            pass

        async def send_json(self, value):
            if self.slow:
                await asyncio.sleep(10)
            self.messages.append(json.loads(json.dumps(value)))

    async def scenario():
        manager = ConnectionManager()
        good, slow = Client(), Client(slow=True)
        await manager.connect(good)
        await manager.connect(slow)
        await manager.broadcast({"created_at": datetime.now(timezone.utc)})
        assert isinstance(good.messages[0]["created_at"], str)
        assert slow not in manager.active_connections
    asyncio.run(scenario())


def test_topology_env_and_production_configuration_fail_closed(monkeypatch):
    monkeypatch.setattr(config, "BACKEND_WORKERS", 2)
    with pytest.raises(RuntimeError, match="one backend worker"):
        config.validate_runtime()
    monkeypatch.setattr(config, "BACKEND_WORKERS", 1)
    monkeypatch.setattr(config, "RUNTIME_MODE", "production")
    monkeypatch.setattr(config, "OPERATOR_IDENTITIES", "{}")
    with pytest.raises(RuntimeError, match="Production credentials"):
        config.validate_runtime()


def test_archival_preserves_incident_and_audit_history():
    from app.services.emergency_service import delete_emergency, get_emergencies
    from app.models.workflow import WorkflowAudit
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        emergency = Emergency(caller_name="Test", emergency_type="Medical", location="Unknown")
        db.add(emergency)
        db.commit()
        assert delete_emergency(db, emergency.id)
        assert db.get(Emergency, emergency.id).archived_at is not None
        assert get_emergencies(db) == []
        assert db.query(WorkflowAudit).filter_by(emergency_id=emergency.id, event_type="incident_archived").count() == 1
    engine.dispose()
