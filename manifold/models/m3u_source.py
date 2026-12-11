"""Model for M3U playlist sources."""

import uuid
from datetime import datetime

from sqlalchemy import Column, String, DateTime, Text, Integer, Boolean

from manifold.models.base import Base


class M3uSource(Base):
    __tablename__ = "m3u_sources"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    name = Column(String, nullable=False)
    url = Column(Text, nullable=False, unique=True)
    stream_mode = Column(String, default="passthrough")
    # When true, newly-ingested channels from this source are created active.
    # Existing channels are untouched so manual deactivations stick.
    auto_activate = Column(Boolean, default=False, nullable=False)
    # How many streams this source can serve at once. Most sources only
    # support one concurrent connection — a second attempt kills the first
    # rather than erroring cleanly, so this is enforced before ever opening
    # a second connection (see stream_manager.py's source concurrency gate).
    max_concurrent_streams = Column(Integer, default=1, nullable=False)
    # "m3u" (default): url is a playlist to fetch and parse. "xtream_api":
    # url is a server base URL, and the channel list is instead pulled via
    # the Xtream JSON API (player_api.php) using xtream_username/password —
    # some panels firewall the plain M3U-text endpoint while leaving the
    # JSON API and actual stream delivery open.
    source_type = Column(String, default="m3u", nullable=False)
    xtream_username = Column(String, nullable=True)
    xtream_password = Column(String, nullable=True)
    # Generic capability flag, not tied to any particular provider: some
    # sources can return a single channel's own guide data on request
    # (keyed by that channel's stream id) instead of requiring a full
    # catalog-wide guide dump just to extract a handful of channels from
    # it. When enabled, EPG for this source's channels is refreshed that
    # way instead of needing a dedicated full-dump EPG source at all.
    per_channel_epg = Column(Boolean, default=False, nullable=False)
    channel_count = Column(Integer, default=0)
    last_ingested_at = Column(DateTime)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
