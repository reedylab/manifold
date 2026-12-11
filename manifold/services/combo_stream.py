"""Combo channel resolution — picks a working real manifest for a combo
channel to ride, in preference order, and keeps riding it until it dies.

A combo channel (Manifest.kind == "combo") has no stream of its own; it
carries an ordered list of real manifest ids (combo_candidate_ids) and
resolves to whichever one is currently reachable at play time. See
manifold/web/routers/stream.py for how the resolved candidate is then
served — identically to any other manifest, just with its id substituted in.

No keep-warm/heavy-refresh here by design — unlike resolver-captured streams,
these sources are stable/cheaply-refetchable, so a candidate only needs
checking at the moment someone actually tries to watch it. Once attached to
a working candidate, resolution stays on it (sticky) until that candidate
actually stops running — it does not proactively switch back to an
earlier-preference candidate just because it becomes free again.
"""

import os
import logging
import threading

from manifold.database import get_session
from manifold.models.manifest import Manifest
from manifold.models.m3u_source import M3uSource
from manifold.services.stream_manager import StreamManagerService

logger = logging.getLogger(__name__)

_combo_active = {}  # combo_manifest_id -> currently-attached candidate manifest_id
_combo_lock = threading.Lock()

# Per-combo locks serializing the "nothing live yet, walk the candidate
# list" cold-start path. Without this, two requests for the same combo
# arriving close together (e.g. two devices tuning in at once) can each
# see "not live yet" for the same in-progress candidate and independently
# start a second, different candidate — wasting a second source's slot for
# what should be one shared session. Keyed per combo so unrelated combos'
# cold starts never block each other.
_combo_resolve_locks = {}
_combo_resolve_locks_meta_lock = threading.Lock()


def _get_combo_resolve_lock(combo_manifest_id):
    with _combo_resolve_locks_meta_lock:
        lock = _combo_resolve_locks.get(combo_manifest_id)
        if lock is None:
            lock = threading.Lock()
            _combo_resolve_locks[combo_manifest_id] = lock
        return lock


def _is_actually_live(candidate_id):
    """is_running() alone only means the background session's thread hasn't
    exited yet — start_proxy/start_stream return True even when a candidate
    has been failing every fetch for the last 15s and just hasn't been
    killed by its own internal bail-out timeout (up to ~30-90s) yet. A combo
    sitting on a candidate in that limbo state would never fail over, which
    defeats the point — so require an actual local playlist file too, the
    same signal stream.py itself uses to decide whether a stream is really
    serving anything."""
    if not StreamManagerService.is_running(candidate_id):
        return False
    playlist = StreamManagerService.playlist_path(candidate_id)
    return os.path.isfile(playlist) and os.path.getsize(playlist) > 0


def _load_candidate_ids(combo_manifest_id):
    with get_session() as session:
        row = (
            session.query(Manifest.combo_candidate_ids)
            .filter(Manifest.id == combo_manifest_id)
            .first()
        )
    return list(row[0] or []) if row else []


def _load_candidate_info(candidate_id):
    with get_session() as session:
        row = (
            session.query(
                Manifest.url, Manifest.headers, Manifest.title,
                M3uSource.stream_mode, M3uSource.id, M3uSource.max_concurrent_streams,
            )
            .outerjoin(M3uSource, Manifest.m3u_source_id == M3uSource.id)
            .filter(Manifest.id == candidate_id)
            .first()
        )
    return row


def _attached_candidate_info(combo_manifest_id):
    """Fast-path check: is there already a confirmed-live candidate
    attached to this combo? Returns the resolve_combo()-shaped tuple if so,
    else None. Cheap — in-memory dict lookup plus a liveness check that's
    itself just a file-existence check, no network I/O."""
    with _combo_lock:
        active = _combo_active.get(combo_manifest_id)
    if not (active and _is_actually_live(active)):
        return None
    info = _load_candidate_info(active)
    if not info:
        return None
    url, headers, title, stream_mode, source_id, max_concurrent = info
    return (active, url, headers, title, stream_mode or "passthrough",
            source_id, max_concurrent or 1)


def resolve_combo(combo_manifest_id):
    """Returns (candidate_id, url, headers, title, stream_mode, source_id,
    max_concurrent_streams) for whichever candidate is live, or None if
    every candidate in the chain is unreachable right now."""
    hit = _attached_candidate_info(combo_manifest_id)
    if hit:
        return hit

    # Cold path (nothing confirmed live yet) — serialize per combo so two
    # requests arriving close together don't each independently walk the
    # candidate list and potentially land on different candidates. The
    # second caller blocks here, then re-checks the fast path once it gets
    # the lock — by then the first caller has very likely already finished
    # and attached something, which the second caller just reuses.
    with _get_combo_resolve_lock(combo_manifest_id):
        hit = _attached_candidate_info(combo_manifest_id)
        if hit:
            return hit

        candidate_ids = _load_candidate_ids(combo_manifest_id)
        for i, candidate_id in enumerate(candidate_ids):
            info = _load_candidate_info(candidate_id)
            if not info:
                continue
            url, headers, title, stream_mode, source_id, max_concurrent = info
            stream_mode = stream_mode or "passthrough"
            if not url:
                continue
            if stream_mode == "proxy":
                starter = StreamManagerService.start_proxy
            elif stream_mode == "relay":
                starter = StreamManagerService.start_relay
            else:
                # Candidates are expected to be proxy/relay-mode sources — a
                # passthrough/ffmpeg candidate inside a combo isn't supported
                # yet (no liveness check exists for those modes without
                # double-starting a session), so skip rather than mis-serve it.
                logger.info("[COMBO] %s: candidate #%d (%s) is %s-mode, not supported in a combo, skipping",
                            combo_manifest_id, i, candidate_id, stream_mode)
                continue
            ok = starter(
                candidate_id, url, headers, channel_title=title or "",
                source_id=source_id, max_concurrent_streams=max_concurrent or 1,
            )
            # start_proxy's own return value isn't trustworthy here — it
            # returns True both when the playlist is genuinely ready AND
            # when its 15s wait just elapsed with nothing to show yet
            # (still "running", not yet self-declared dead). Only
            # _is_actually_live confirms a real playlist exists before we
            # commit the combo to this candidate.
            if ok and _is_actually_live(candidate_id):
                with _combo_lock:
                    _combo_active[combo_manifest_id] = candidate_id
                if i > 0:
                    logger.info("[COMBO] %s: attached to candidate #%d (%s)",
                                combo_manifest_id, i, candidate_id)
                return (candidate_id, url, headers, title, stream_mode,
                        source_id, max_concurrent or 1)
            logger.info("[COMBO] %s: candidate #%d (%s) unavailable, trying next",
                        combo_manifest_id, i, candidate_id)

        logger.warning("[COMBO] %s: all %d candidate(s) unavailable",
                        combo_manifest_id, len(candidate_ids))
        with _combo_lock:
            _combo_active.pop(combo_manifest_id, None)
        return None
