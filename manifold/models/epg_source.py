"""Model for EPG (XMLTV) sources, linked to an M3U source."""

import uuid
from datetime import datetime

from sqlalchemy import Column, String, DateTime, Text, Integer, ForeignKey

from manifold.models.base import Base


class EpgSource(Base):
    __tablename__ = "epg_sources"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    name = Column(String, nullable=False)
    url = Column(Text, nullable=False)
    m3u_source_id = Column(String, ForeignKey("m3u_sources.id", ondelete="CASCADE"), nullable=False)
    # "xmltv" (default): url is a real feed to fetch on the normal ingest
    # schedule. "per_channel": an auto-managed row standing in for a
    # linked source's per_channel_epg capability — url is a sentinel, not
    # fetchable, and this row is refreshed by the per-channel path instead
    # of the generic fetch-this-url ingest loop.
    source_type = Column(String, default="xmltv", nullable=False)
    channel_count = Column(Integer, default=0)
    last_ingested_at = Column(DateTime)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
