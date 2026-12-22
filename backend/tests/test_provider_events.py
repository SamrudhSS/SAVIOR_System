import json

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models.emergency import Emergency
from app.models.provider_event import ProviderEvent
from app.services.provider_event_service import preserve_event


def test_snapshot_evidence_is_deduped_linear_and_transactional():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        record = Emergency(caller_name="Fixture", emergency_type="Medical", location="Unknown")
        db.add(record)
        db.commit()
        previous = ""
        for i in range(1, 11):
            snapshot = "x" * (i * 100)
            body = {"call_id": "fixture", "transcript_text": snapshot}
            preserve_event(db, record.id, "snapshot", body, previous)
            db.commit()
            preserve_event(db, record.id, "snapshot", body, previous)
            db.commit()
            previous = snapshot
        rows = db.query(ProviderEvent).all()
        assert len(rows) == 10
        assert sum(len(json.loads(row.payload_json)["transcript_delta"]) for row in rows) == 1000
        preserve_event(db, record.id, "terminal", {"transcript": "final"})
        db.rollback()
        assert db.query(ProviderEvent).count() == 10
    engine.dispose()


def test_evidence_cannot_be_reassigned_or_store_ack_capability():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        first = Emergency(caller_name="Fixture", emergency_type="Medical", location="Unknown")
        second = Emergency(caller_name="Other", emergency_type="Medical", location="Unknown")
        db.add_all([first, second])
        db.commit()
        body = {"ack_token": "private-fixture", "call_id": "one-call"}
        preserve_event(db, first.id, "station_ack", body)
        db.commit()
        assert "private-fixture" not in db.query(ProviderEvent).one().payload_json
        with pytest.raises(HTTPException) as exc:
            preserve_event(db, second.id, "station_ack", body)
        assert exc.value.status_code == 409
    engine.dispose()
