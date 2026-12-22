"""Exact inbound identity resolution; no speech, phone, or similarity joins."""
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.emergency import Emergency
from app.models.intake import CallIdentity


class IdentityConflict(ValueError):
    pass


def assert_execution_identity(db: Session, record: Emergency, identity: str | None) -> None:
    """A known alias cannot bootstrap an unrelated new execution into its call."""
    if not identity or not record.inbound_execution_id:
        return
    if identity in {record.inbound_execution_id, record.bolna_call_id}:
        return
    alias = db.get(CallIdentity, identity)
    if not alias or alias.emergency_id != record.id:
        raise IdentityConflict("New execution identity contradicts the incident's bound call")


def resolve_identity(db: Session, identities: list[str]) -> Emergency | None:
    identities = list(dict.fromkeys(value.strip() for value in identities if value and value.strip()))
    if not identities:
        return None
    alias_ids = {row.emergency_id for row in db.query(CallIdentity).filter(CallIdentity.identity.in_(identities)).all()}
    legacy = db.query(Emergency).filter(or_(Emergency.bolna_call_id.in_(identities), Emergency.inbound_execution_id.in_(identities))).all()
    owners = alias_ids | {row.id for row in legacy}
    if len(owners) > 1:
        raise IdentityConflict("Provider identities belong to different incidents")
    if not owners:
        return None
    # Locking reads must refresh identity-map objects after waiting for another
    # callback transaction; otherwise stale completed flags can replay work.
    return db.query(Emergency).filter(Emergency.id == next(iter(owners))).populate_existing().with_for_update().first()


def bind_identities(db: Session, record: Emergency, identities: list[str]) -> None:
    for identity in dict.fromkeys(identities):
        existing = db.get(CallIdentity, identity)
        if existing and existing.emergency_id != record.id:
            raise IdentityConflict("Provider identity is already bound")
        if not existing:
            db.add(CallIdentity(identity=identity, emergency_id=record.id))
    db.flush()
