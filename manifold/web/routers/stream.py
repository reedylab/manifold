"""Stream router — passthrough proxy or FFmpeg HLS with filler overlays."""

import os
import re
import logging
from urllib.parse import urljoin, quote

import requests as http_requests
from fastapi import APIRouter, Query, HTTPException
from starlette.responses import Response, StreamingResponse, FileResponse

from manifold.database import get_session
from manifold.models.manifest import Manifest
from manifold.models.m3u_source import M3uSource
from manifold.services.stream_manager import StreamManagerService

logger = logging.getLogger(__name__)
router = APIRouter()

MANIFEST_ID_RE = re.compile(r"^[a-f0-9-]+$")
PLAYLIST_SUFFIX_RE = re.compile(r"\.m3u8?(\?|$)", re.I)
CHUNK = 16384
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


@router.get("/{manifest_id}.m3u8")
def stream_playlist(manifest_id: str, src: str = Query(default=None)):
    if not MANIFEST_ID_RE.match(manifest_id):
        raise HTTPException(status_code=400)
    if src:
        return _proxy_m3u8(manifest_id, src)

    with get_session() as session:
        kind_row = (
            session.query(Manifest.kind)
            .filter(Manifest.id == manifest_id)
            .first()
        )
    if kind_row and kind_row[0] == "combo":
        from manifold.services.combo_stream import resolve_combo
        resolved = resolve_combo(manifest_id)
        if not resolved:
            raise HTTPException(status_code=502)
        target_id, url, headers, title, stream_mode, source_id, max_concurrent = resolved
    else:
        with get_session() as session:
            m = (
                session.query(
                    Manifest.url, Manifest.headers, Manifest.title,
                    M3uSource.stream_mode, M3uSource.id, M3uSource.max_concurrent_streams,
                )
                .outerjoin(M3uSource, Manifest.m3u_source_id == M3uSource.id)
                .filter(Manifest.id == manifest_id)
                .first()
            )
        if not m:
            raise HTTPException(status_code=404)
        url, headers, title, stream_mode, source_id, max_concurrent = m
        stream_mode = stream_mode or "passthrough"
        target_id = manifest_id

    if stream_mode == "ffmpeg":
        StreamManagerService.touch(target_id)
        if not StreamManagerService.is_running(target_id):
            StreamManagerService.start_stream(target_id, url, headers, channel_title=title or "",
                                               source_id=source_id, max_concurrent_streams=max_concurrent or 1)
        playlist = StreamManagerService.playlist_path(target_id)
        if os.path.isfile(playlist):
            return _serve_local_playlist(target_id, playlist)
        if PLAYLIST_SUFFIX_RE.search(url):
            return _proxy_m3u8(target_id, url)
        raise HTTPException(status_code=503)
    elif stream_mode == "relay":
        # No upstream playlist exists at all for this mode (a continuous
        # raw stream, e.g. an Xtream /live/.../id.ts endpoint) — there's
        # nothing to single-shot proxy while waiting, just wait for the
        # local segmenter.
        StreamManagerService.touch(target_id)
        if not StreamManagerService.is_running(target_id):
            StreamManagerService.start_relay(target_id, url, headers, channel_title=title or "",
                                              source_id=source_id, max_concurrent_streams=max_concurrent or 1)
        playlist = StreamManagerService.playlist_path(target_id)
        if os.path.isfile(playlist):
            return _serve_local_playlist(target_id, playlist)
        raise HTTPException(status_code=503)
    elif stream_mode == "proxy":
        StreamManagerService.touch(target_id)
        if not StreamManagerService.is_running(target_id):
            StreamManagerService.start_proxy(target_id, url, headers, channel_title=title or "",
                                              source_id=source_id, max_concurrent_streams=max_concurrent or 1)
        playlist = StreamManagerService.playlist_path(target_id)
        if os.path.isfile(playlist):
            return _serve_local_playlist(target_id, playlist)
        # No filler in proxy mode — if the first segment hasn't landed yet,
        # fall through to the request-time proxy for this single playlist hit.
        # Only valid when the source itself is a playlist resource — a raw
        # continuous stream (e.g. a plain .ts endpoint) has no m3u8 text to
        # parse, and trying crashes (_proxy_m3u8 would treat raw video bytes
        # as playlist lines). The local segmenter is still running in the
        # background regardless; the client's next poll picks it up once ready.
        if PLAYLIST_SUFFIX_RE.search(url):
            return _proxy_m3u8(target_id, url)
        raise HTTPException(status_code=503)
    else:
        return _proxy_m3u8(target_id, url)


@router.get("/{manifest_id}/{segment:path}")
def stream_segment(manifest_id: str, segment: str):
    if not MANIFEST_ID_RE.match(manifest_id):
        raise HTTPException(status_code=400)
    StreamManagerService.touch(manifest_id)
    p = os.path.join(StreamManagerService.stream_dir(manifest_id), segment)
    if os.path.isfile(p):
        return FileResponse(p, media_type="video/mp2t")
    raise HTTPException(status_code=404)


@router.get("/proxy")
def proxy_segment(url: str = Query(default=None)):
    if not url:
        raise HTTPException(status_code=400)
    return _proxy_bytes(url)


def _serve_local_playlist(mid, path):
    with open(path) as f:
        body = f.read()
    lines = []
    for line in body.splitlines():
        s = line.strip()
        if s and not s.startswith("#") and s.endswith(".ts"):
            s = f"/stream/{mid}/{s}"
        lines.append(s)
    return Response("\n".join(lines) + "\n", media_type="application/vnd.apple.mpegurl")


def _proxy_m3u8(mid, url):
    try:
        r = http_requests.get(url, headers={"User-Agent": UA}, timeout=15, allow_redirects=True)
        r.raise_for_status()
    except Exception as e:
        logger.error("Proxy m3u8 failed: %s", e)
        raise HTTPException(status_code=502)
    lines = []
    for line in r.text.splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            a = urljoin(r.url, s)
            s = f"/stream/{mid}.m3u8?src={quote(a, safe='')}" if any(s.endswith(x) for x in (".m3u8", ".m3u")) else f"/stream/proxy?url={quote(a, safe='')}"
        lines.append(s)
    return Response("\n".join(lines) + "\n", media_type="application/vnd.apple.mpegurl")


def _proxy_bytes(url):
    try:
        r = http_requests.get(url, headers={"User-Agent": UA}, stream=True, timeout=15, allow_redirects=True)
        r.raise_for_status()
    except Exception as e:
        logger.error("Proxy failed: %s", e)
        raise HTTPException(status_code=502)

    def gen():
        try:
            for c in r.iter_content(chunk_size=CHUNK):
                yield c
        except Exception:
            pass
        finally:
            r.close()

    return StreamingResponse(gen(), media_type=r.headers.get("Content-Type", "video/mp2t"))
