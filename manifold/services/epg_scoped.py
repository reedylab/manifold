"""Per-channel EPG — for sources that can return one channel's own guide
data on request (keyed by that channel's stream id) instead of requiring a
full catalog-wide XMLTV dump just to extract a handful of channels from it.

Generic by design: gated by M3uSource.per_channel_epg, a plain capability
flag any source can have — nothing here is specific to a particular
provider. A combo channel has no stream URL of its own to request EPG
for, so this walks its candidate list (in the same preference order
stream resolution uses) and uses the first candidate whose source has the
flag set; a direct (non-combo) channel is its own sole candidate.

Produces the same XMLTV-fragment-in-Epg.epg_data shape the full-dump path
(epg_ingest.py) already produces, so xmltv_generator.py needs no changes
to consume either — it only ever matches on Manifest.tvg_id == Epg.channel_id,
which this sets on the target channel directly.
"""

import base64
import logging
import re
import uuid
from datetime import datetime

import requests

from manifold.database import get_session
from manifold.models.epg import Epg
from manifold.models.epg_source import EpgSource
from manifold.models.m3u_source import M3uSource
from manifold.models.manifest import Manifest

logger = logging.getLogger(__name__)

STREAM_ID_RE = re.compile(r"/(\d+)\.[a-zA-Z0-9]+$")


def _extract_stream_id(url: str) -> str | None:
    m = STREAM_ID_RE.search(url or "")
    return m.group(1) if m else None


def _b64(s: str) -> str:
    if not s:
        return ""
    try:
        return base64.b64decode(s).decode("utf-8", errors="replace")
    except Exception:
        return ""


def _xmltv_ts(s: str) -> str | None:
    """'YYYY-MM-DD HH:MM:SS' -> XMLTV 'YYYYMMDDHHMMSS +0000'."""
    try:
        dt = datetime.strptime(s.strip(), "%Y-%m-%d %H:%M:%S")
        return dt.strftime("%Y%m%d%H%M%S") + " +0000"
    except Exception:
        return None


def _escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _listing_to_fragment(listing: dict) -> str | None:
    start = _xmltv_ts(listing.get("start", ""))
    stop = _xmltv_ts(listing.get("end", ""))
    if not start or not stop:
        return None
    title = _escape(_b64(listing.get("title", "")) or "Unknown")
    desc = _escape(_b64(listing.get("description", "")))
    desc_el = f'<desc lang="en">{desc}</desc>' if desc else ""
    return f'<programme start="{start}" stop="{stop}"><title lang="en">{title}</title>{desc_el}</programme>'


def _fetch_scoped_listings(base_url: str, username: str, password: str, stream_id: str) -> list | None:
    try:
        r = requests.get(
            f"{base_url.rstrip('/')}/player_api.php",
            params={"username": username, "password": password,
                    "action": "get_simple_data_table", "stream_id": stream_id},
            timeout=20,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        listings = data.get("epg_listings")
        return listings if isinstance(listings, list) else None
    except Exception as e:
        logger.debug("Scoped EPG fetch failed for stream %s: %s", stream_id, e)
        return None


def _get_or_create_scoped_epg_source(session, m3u_source) -> str:
    sentinel_url = f"per-channel://{m3u_source.id}"
    existing = (
        session.query(EpgSource)
        .filter_by(m3u_source_id=m3u_source.id, source_type="per_channel")
        .first()
    )
    if existing:
        return existing.id
    es = EpgSource(
        id=str(uuid.uuid4()),
        name=f"{m3u_source.name} (per-channel)",
        url=sentinel_url,
        m3u_source_id=m3u_source.id,
        source_type="per_channel",
        created_at=datetime.utcnow(),
    )
    session.add(es)
    session.flush()
    return es.id


def refresh_channel_epg(manifest_id: str) -> bool:
    """Returns True if EPG was found and attached via a scoped lookup on
    one of this channel's candidates, False if none of them qualify or
    none actually have data (leaves existing EPG/dummy fallback as-is)."""
    with get_session() as session:
        target = session.query(Manifest).filter_by(id=manifest_id).first()
        if not target:
            return False
        candidate_ids = (
            list(target.combo_candidate_ids or []) if target.kind == "combo" else [manifest_id]
        )
        target_title = target.title

    for candidate_id in candidate_ids:
        with get_session() as session:
            row = (
                session.query(
                    Manifest.url, Manifest.tvg_logo,
                    M3uSource.id, M3uSource.name, M3uSource.url,
                    M3uSource.xtream_username, M3uSource.xtream_password,
                    M3uSource.per_channel_epg,
                )
                .join(M3uSource, Manifest.m3u_source_id == M3uSource.id)
                .filter(Manifest.id == candidate_id)
                .first()
            )
        if not row:
            continue
        (cand_url, cand_logo, source_id, source_name, source_base_url,
         username, password, per_channel_epg) = row
        if not per_channel_epg or not username or not password:
            continue
        stream_id = _extract_stream_id(cand_url)
        if not stream_id:
            continue

        listings = _fetch_scoped_listings(source_base_url, username, password, stream_id)
        if not listings:
            logger.info("[EPG] %s: candidate %s has no scoped EPG, trying next",
                        manifest_id, candidate_id)
            continue

        fragments = [f for f in (_listing_to_fragment(l) for l in listings) if f]
        if not fragments:
            continue

        channel_id = f"scoped.{stream_id}.{source_id}"
        with get_session() as session:
            epg_source_id = _get_or_create_scoped_epg_source(
                session, session.query(M3uSource).filter_by(id=source_id).first()
            )
            existing = session.query(Epg).filter_by(
                channel_id=channel_id, epg_source_id=epg_source_id
            ).first()
            epg_data = "\n".join(fragments)
            if existing:
                existing.channel_name = target_title
                existing.icon_url = cand_logo
                existing.epg_data = epg_data
                existing.last_updated = datetime.utcnow()
            else:
                session.add(Epg(
                    id=str(uuid.uuid4()),
                    channel_id=channel_id,
                    channel_name=target_title,
                    epg_source_id=epg_source_id,
                    icon_url=cand_logo,
                    epg_data=epg_data,
                    last_updated=datetime.utcnow(),
                ))
            # Point the target channel (the combo itself, or the direct
            # channel) at this data — xmltv_generator's existing tvg_id ==
            # Epg.channel_id match picks it up with no changes there.
            target_row = session.query(Manifest).filter_by(id=manifest_id).first()
            if target_row:
                target_row.tvg_id = channel_id

        logger.info("[EPG] %s: attached scoped EPG from candidate %s (%s), %d programmes",
                    manifest_id, candidate_id, source_name, len(fragments))
        return True

    return False


def refresh_all() -> dict:
    with get_session() as session:
        ids = [
            m.id for m in session.query(Manifest.id)
            .filter(Manifest.active == True, Manifest.kind.in_(("combo", "master")))
            .all()
        ]
    attached = 0
    for mid in ids:
        try:
            if refresh_channel_epg(mid):
                attached += 1
        except Exception as e:
            logger.warning("[EPG] scoped refresh failed for %s: %s", mid, e)
    logger.info("[EPG] scoped refresh: %d/%d channels attached", attached, len(ids))
    return {"ok": True, "checked": len(ids), "attached": attached}
