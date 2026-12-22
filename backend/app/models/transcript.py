from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, Column, Integer, Text, Boolean, DateTime, ForeignKey

from app.core.database import Base


class TranscriptChunk(Base):
    __tablename__ = "transcript_chunks"
    __table_args__ = (CheckConstraint("length(chunk_text) > 0", name="ck_transcript_chunk_nonempty"),)

    id = Column(Integer, primary_key=True)
    emergency_id = Column(Integer, ForeignKey("emergencies.id", ondelete="CASCADE"), nullable=False, index=True)
    chunk_text = Column(Text, nullable=False)
    is_final = Column(Boolean, default=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
