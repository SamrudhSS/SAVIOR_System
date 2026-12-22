import asyncio

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.core.schema import load_models
from app.models.dispatch_record import DispatchRecord
from app.models.emergency import Emergency
from app.models.station import Station
from app.services import dispatch_service
from app.services.message_service import MessageService
from app.services.workflow_service import run_workflow_jobs_once


def test_required_services_submit_concurrently(monkeypatch):
    async def scenario():
        load_models()
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        factory = sessionmaker(bind=engine, autoflush=False)
        started = []
        ready = asyncio.Event()

        class FakeProvider(MessageService):
            async def send_dispatch(self, station_phone, incident):
                started.append(incident["station_type"])
                if len(started) == 3:
                    ready.set()
                await asyncio.wait_for(ready.wait(), 3)
                return f"fake-{incident['dispatch_record_id']}"

            async def get_ack_status(self, call_id):
                return None

        async def validation(db, emergency):
            return {"status": "validated"}

        async def ranking(db, emergency):
            return [{"station": station} for station in db.query(Station).order_by(Station.id)]

        monkeypatch.setattr(dispatch_service, "_default_message_service", FakeProvider())
        monkeypatch.setattr(dispatch_service, "run_validation_pipeline", validation)
        monkeypatch.setattr(dispatch_service, "run_ranking_pipeline", ranking)
        with factory() as db:
            for index, kind in enumerate(("police", "medical", "rescue")):
                db.add(Station(name=kind, type=kind, latitude=15, longitude=75,
                               address="Synthetic", phone=f"+91000000000{index}"))
            incident = Emergency(caller_name="Synthetic", emergency_type="police,medical,rescue",
                                 location="Synthetic", latitude=15, longitude=75)
            db.add(incident)
            db.commit()
            incident_id = incident.id
            await dispatch_service.auto_run_full_pipeline(db, incident)
        await run_workflow_jobs_once(factory)
        await run_workflow_jobs_once(factory)
        with factory() as db:
            records = db.query(DispatchRecord).filter_by(emergency_id=incident_id).all()
            assert {record.service_type for record in records} == {"police", "medical", "rescue"}
            assert len(records) == len(started) == 3
            assert all(record.submission_state == "accepted" for record in records)
        engine.dispose()

    asyncio.run(scenario())
