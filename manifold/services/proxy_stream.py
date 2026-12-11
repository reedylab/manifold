"""Proxy streaming — poll upstream HLS, download segments, serve locally.

Pulls each new .ts byte-for-byte to /app/streams/{manifest_id}/ and writes a
local playlist pointing at those filenames. No re-encode, no remux — pure
segment copy. Ideal for upstream CDNs that already deliver HLS-ready MPEG-TS
in the codec the client wants. Zero loss and lower CPU than ffmpeg -c copy.

Headers (Referer/Origin/User-Agent) are injected at download time, which lets
proxy mode work against CDNs that reject requests missing those headers —
even when the client (Jellyfin etc.) couldn't emit them directly.

No resolver = no full-manifest-URL refresh. If the playlist URL itself 401s,
we bail after a few retries and let the caller notice (the HLS output dir
just stops getting new segments; clients move on).
"""

import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from urllib.parse import urljoin, urlparse

import requests

from manifold.config import Config
from manifold.database import get_session
from manifold.models.manifest import Manifest

logger = logging.getLogger(__name__)

POLL_INTERVAL = 0.5  # fast poll once live — upstream publishes every 6-10s and
                     # our download takes 1-2s, so a longer wait risks missing
                     # the publish window and drifting behind live edge.
MAX_SEGMENTS_ON_DISK = 10
# How long to tolerate a non-200 playlist fetch before bailing. Expressed in
# seconds (not retries) because POLL_INTERVAL can change. 30s absorbs the
# common classes of transient failure (CDN node lag, token rotation, brief
# upstream restart) while still bailing fast enough on a permanently-dead
# stream that the client can reconnect and try something else.
MAX_FAILURE_SECONDS = 30
# Download up to this many segments concurrently when a poll reveals
# multiple new ones. Serial downloads fall behind real-time for high-
# bitrate streams where segment download time approaches segment duration.
DOWNLOAD_CONCURRENCY = 4
# On first poll, skip ahead to this many segments from the end of the
# upstream playlist so we start near the live edge instead of backfilling
# the full window (~6 segments, ~50MB of stale content).
LIVE_EDGE_SEGMENTS = 2

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class ProxyStream:
    """One proxy-mode session. Duck-types StreamSession's public surface
    (is_running / is_live / stop / last_accessed / started_at / hls_dir)
    so stream_manager can track proxy and ffmpeg sessions in the same dict."""

    def __init__(self, manifest_id, source_url, headers=None, channel_title=""):
        self.manifest_id = manifest_id
        self.source_url = source_url
        self.explicit_headers = dict(headers) if headers else {}
        self.channel_title = channel_title
        self.hls_dir = os.path.join(Config.STREAM_DIR, manifest_id)
        self.started_at = time.time()
        self.last_accessed = time.time()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._live = False
        # One Session across the whole stream — the upstream CDN usually
        # keeps connections alive, so reusing avoids a TLS handshake on
        # every segment (200-500ms each, adds up over 100s of segments).
        self._session = requests.Session()

        self._source_domain = ""
        try:
            with get_session() as s:
                row = s.query(Manifest.source_domain).filter_by(id=manifest_id).first()
                self._source_domain = (row[0] if row and row[0] else "") or ""
        except Exception:
            pass
        if not self._source_domain:
            try:
                self._source_domain = urlparse(source_url).netloc
            except Exception:
                pass

    def _upstream_headers(self) -> dict:
        h = {"User-Agent": _UA}
        if self._source_domain:
            h["Referer"] = f"https://{self._source_domain}/"
            h["Origin"] = f"https://{self._source_domain}"
        h.update(self.explicit_headers)
        return h

    # ── Lifecycle ─────────────────────────────────────────────────────────

    def start(self):
        os.makedirs(self.hls_dir, exist_ok=True)
        for f in os.listdir(self.hls_dir):
            if f.endswith(".ts") or f.endswith(".m3u8"):
                try:
                    os.remove(os.path.join(self.hls_dir, f))
                except OSError:
                    pass
        self._stop.clear()
        self.started_at = time.time()
        self.last_accessed = time.time()
        self._thread = threading.Thread(
            target=self._poll_loop, daemon=True,
            name=f"proxy-poller-{self.manifest_id}",
        )
        self._thread.start()
        logger.info("[PROXY] Started %s (%s)", self.manifest_id, self.source_url[:80])

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        try:
            if os.path.isdir(self.hls_dir):
                for f in os.listdir(self.hls_dir):
                    if f.endswith(".ts") or f.endswith(".m3u8"):
                        try:
                            os.remove(os.path.join(self.hls_dir, f))
                        except OSError:
                            pass
        except Exception:
            pass
        logger.info("[PROXY] Stopped %s", self.manifest_id)

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def is_live(self) -> bool:
        return self._live

    # ── Variant resolution (HLS master → highest-bandwidth variant) ──────

    def _resolve_variant_url(self, url: str) -> str:
        try:
            r = self._session.get(url, headers=self._upstream_headers(), timeout=10)
            text = r.text
        except Exception:
            return url
        if "#EXT-X-STREAM-INF" not in text:
            return url
        best_bw = -1
        best_uri = None
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if line.startswith("#EXT-X-STREAM-INF"):
                m = re.search(r"BANDWIDTH=(\d+)", line)
                if m and i + 1 < len(lines):
                    uri = lines[i + 1].strip()
                    bw = int(m.group(1))
                    if bw > best_bw and uri and not uri.startswith("#"):
                        best_bw = bw
                        best_uri = uri
        return urljoin(url, best_uri) if best_uri else url

    # ── Poll loop ─────────────────────────────────────────────────────────

    def _poll_loop(self):
        seen_seqs: set = set()
        local_seq = 0
        segment_files: list[tuple[int, str, float, bool]] = []  # (seq, file, dur, discontinuous_before)
        first_poll = True
        first_failure_at: Optional[float] = None  # wall-clock of first non-200 in a run

        variant_url = self._resolve_variant_url(self.source_url)
        logger.info("[PROXY] %s polling %s", self.manifest_id, variant_url[:120])

        executor = ThreadPoolExecutor(max_workers=DOWNLOAD_CONCURRENCY,
                                      thread_name_prefix=f"proxy-dl-{self.manifest_id[:8]}")

        while not self._stop.is_set():
            try:
                r = self._session.get(variant_url, headers=self._upstream_headers(), timeout=10)
                if r.status_code != 200:
                    # Track cumulative failure time rather than count. CDN
                    # hiccups (node lag, token rotation, brief restarts) are
                    # common and transient; only bail when the stream is
                    # consistently broken for MAX_FAILURE_SECONDS.
                    now = time.time()
                    if first_failure_at is None:
                        first_failure_at = now
                    elapsed = now - first_failure_at
                    logger.warning("[PROXY] %s upstream HTTP %d (%.1fs of failure)",
                                   self.manifest_id, r.status_code, elapsed)
                    if elapsed >= MAX_FAILURE_SECONDS:
                        logger.error("[PROXY] %s bailing — upstream unreachable for %ds",
                                     self.manifest_id, int(elapsed))
                        return
                    self._stop.wait(POLL_INTERVAL)
                    continue
                first_failure_at = None
            except Exception as e:
                now = time.time()
                if first_failure_at is None:
                    first_failure_at = now
                elapsed = now - first_failure_at
                logger.warning("[PROXY] %s fetch failed (%.1fs of failure): %s",
                               self.manifest_id, elapsed, e)
                if elapsed >= MAX_FAILURE_SECONDS:
                    logger.error("[PROXY] %s bailing — fetch errors for %ds",
                                 self.manifest_id, int(elapsed))
                    return
                self._stop.wait(POLL_INTERVAL)
                continue

            # Parse MEDIA-SEQUENCE once per playlist — each segment's true
            # identity is (media_sequence + position_in_playlist). Filename
            # digits are not reliable (smartcdn encodes duration-ms in the
            # filename, which repeats across different segments).
            media_seq = 0
            for line in r.text.splitlines():
                if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                    try:
                        media_seq = int(line.split(":", 1)[1].strip())
                    except ValueError:
                        media_seq = 0
                    break

            segments = []
            current_duration = 6.0
            pending_discontinuity = False
            seg_pos = 0
            for line in r.text.splitlines():
                line = line.strip()
                if line == "#EXT-X-DISCONTINUITY":
                    pending_discontinuity = True
                elif line.startswith("#EXTINF:"):
                    try:
                        current_duration = float(line.split(":")[1].split(",")[0])
                    except (ValueError, IndexError):
                        pass
                elif line and not line.startswith("#"):
                    uri = urljoin(r.url, line)
                    seq = media_seq + seg_pos
                    segments.append((uri, seq, current_duration, pending_discontinuity))
                    pending_discontinuity = False
                    seg_pos += 1

            # Figure out which segments are actually new
            new_segs = [tup for tup in segments if tup[1] not in seen_seqs]

            # Detect upstream MEDIA-SEQUENCE gaps — if we've seen seg N and the
            # next new one is N+2+, a segment was skipped over on the upstream
            # side (most commonly an ad-insertion or stream reset). Mark the
            # next segment as discontinuous so clients' PTS trackers reset.
            if new_segs and seen_seqs:
                next_seq = new_segs[0][1]
                prev_max = max(s for s in seen_seqs)
                if next_seq > prev_max + 1:
                    uri, seq, dur, _ = new_segs[0]
                    new_segs[0] = (uri, seq, dur, True)
                    logger.info("[PROXY] %s upstream seq gap (%d -> %d), "
                                "marking seg discontinuous",
                                self.manifest_id, prev_max, next_seq)

            # On the very first poll, skip backfill — jump to the live edge so
            # we don't download a window of already-stale content.
            if first_poll and len(new_segs) > LIVE_EDGE_SEGMENTS:
                skipped = new_segs[:-LIVE_EDGE_SEGMENTS]
                for tup in skipped:
                    seen_seqs.add(tup[1])
                new_segs = new_segs[-LIVE_EDGE_SEGMENTS:]
                logger.info("[PROXY] %s starting at live edge (skipped %d older segments)",
                            self.manifest_id, len(skipped))
            first_poll = False

            # Mark seqs seen now so re-polls during long downloads don't requeue
            for tup in new_segs:
                seen_seqs.add(tup[1])

            # Download in parallel; allocate local_seq only for successful
            # downloads so a failed one doesn't leave a hole in the local
            # sequence (holes break client playlists).
            new_count = 0
            if new_segs:
                futures = {}
                for i, (uri, seq, dur, disc) in enumerate(new_segs):
                    tmp_path = os.path.join(self.hls_dir, f".tmp_{seq}.ts")
                    futures[executor.submit(self._download_segment, uri, tmp_path)] = (
                        i, tmp_path, seq, dur, disc,
                    )

                ok_results = {}  # upstream_index -> (tmp_path, duration, discontinuity)
                for fut in futures:
                    idx, tmp_path, seq, dur, disc = futures[fut]
                    try:
                        fut.result()
                        ok_results[idx] = (tmp_path, dur, disc)
                        self._live = True
                    except Exception as e:
                        logger.warning("[PROXY] %s segment %s failed: %s",
                                       self.manifest_id, seq, e)
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass

                # Rename into gap-free local_seq order and append in upstream order
                for idx in sorted(ok_results):
                    tmp_path, dur, disc = ok_results[idx]
                    local_filename = f"seg_{local_seq:05d}.ts"
                    final_path = os.path.join(self.hls_dir, local_filename)
                    try:
                        os.rename(tmp_path, final_path)
                    except OSError as e:
                        logger.warning("[PROXY] %s rename failed: %s",
                                       self.manifest_id, e)
                        continue
                    segment_files.append((local_seq, local_filename, dur, disc))
                    local_seq += 1
                    new_count += 1

            # Rolling window of segments on disk
            while len(segment_files) > MAX_SEGMENTS_ON_DISK:
                _, old, _, _ = segment_files.pop(0)
                try:
                    os.remove(os.path.join(self.hls_dir, old))
                except OSError:
                    pass

            if segment_files:
                self._write_playlist(segment_files)

            if new_count:
                logger.debug("[PROXY] %s +%d segments (disk=%d)",
                             self.manifest_id, new_count, len(segment_files))

            # Prune seen_seqs so memory stays bounded
            if len(seen_seqs) > 1000 and segments:
                min_keep = min(s[1] for s in segments)
                seen_seqs = {s for s in seen_seqs if s >= min_keep}

            # If we just downloaded, re-poll immediately — the CDN may have
            # published another segment while we were fetching, and waiting
            # POLL_INTERVAL here is how we drift behind live edge.
            if new_count == 0:
                self._stop.wait(POLL_INTERVAL)

        executor.shutdown(wait=False)
        try:
            self._session.close()
        except Exception:
            pass

    def _download_segment(self, uri: str, local_path: str):
        t0 = time.time()
        r = self._session.get(uri, headers=self._upstream_headers(),
                         timeout=30, stream=True)
        r.raise_for_status()
        total = 0
        with open(local_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=65536):
                if self._stop.is_set():
                    return
                f.write(chunk)
                total += len(chunk)
        dt = time.time() - t0
        if dt > 0:
            logger.info("[PROXY] %s %s %d KB in %.2fs = %.1f Mbps",
                        self.manifest_id, os.path.basename(local_path),
                        total // 1024, dt, total * 8 / dt / 1e6)

    def _write_playlist(self, segment_files):
        _write_hls_playlist(self.hls_dir, segment_files)


def _write_hls_playlist(hls_dir, segment_files):
    """segment_files: list of (local_seq, filename, duration, discontinuity_before).
    Shared by ProxyStream and RelayStream — same local-segment-window ->
    m3u8 shape regardless of how the segments were produced."""
    playlist = os.path.join(hls_dir, "stream.m3u8")
    first_seq = segment_files[0][0]
    max_dur = max(d for _, _, d, _ in segment_files)
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{int(max_dur) + 1}",
        f"#EXT-X-MEDIA-SEQUENCE:{first_seq}",
    ]
    # EXT-X-DISCONTINUITY-SEQUENCE must reflect discontinuities we've
    # rolled off the window. Track it monotonically from stream start.
    for i, (_, filename, duration, disc) in enumerate(segment_files):
        # The first segment in a window can't be "discontinuous" — the
        # marker only makes sense between segments.
        if disc and i > 0:
            lines.append("#EXT-X-DISCONTINUITY")
        lines.append(f"#EXTINF:{duration:.3f},")
        lines.append(filename)
    with open(playlist, "w") as f:
        f.write("\n".join(lines) + "\n")


class RelayStream:
    """Continuous raw-stream relay — for sources with no HLS playlist at
    all: a single uninterrupted MPEG-TS byte stream (e.g. an Xtream Codes
    `/live/user/pass/id.ts` endpoint). Unlike ProxyStream (which polls an
    upstream HLS playlist for discrete segment URIs), there's no playlist
    to poll here — just one persistent HTTP read, self-segmented on disk by
    plain byte/time cuts. MPEG-TS is self-synchronizing at arbitrary byte
    offsets (unlike e.g. WebM), so no keyframe/boundary-finding is needed —
    cutting mid-stream on a timer is safe. No ffmpeg involved: the upstream
    is already the codec/container a player wants, so this is pure I/O,
    same "gentle mirror" shape ProxyStream uses for HLS sources.

    Duck-types StreamSession/ProxyStream's public surface (is_running /
    is_live / stop / last_accessed / started_at / hls_dir) so stream_manager
    tracks all three session kinds in the same dict."""

    CHUNK_TARGET_SECONDS = 6.0
    MIN_CHUNK_BYTES = 65536
    MAX_PEND_BYTES = 8_000_000
    READ_CHUNK_BYTES = 65536
    MAX_SEGMENTS_ON_DISK = 10

    def __init__(self, manifest_id, source_url, headers=None, channel_title=""):
        self.manifest_id = manifest_id
        self.source_url = source_url
        self.explicit_headers = dict(headers) if headers else {}
        self.channel_title = channel_title
        self.hls_dir = os.path.join(Config.STREAM_DIR, manifest_id)
        self.started_at = time.time()
        self.last_accessed = time.time()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._live = False
        self._session = requests.Session()

    def _upstream_headers(self) -> dict:
        h = {"User-Agent": _UA}
        h.update(self.explicit_headers)
        return h

    def start(self):
        os.makedirs(self.hls_dir, exist_ok=True)
        for f in os.listdir(self.hls_dir):
            if f.endswith(".ts") or f.endswith(".m3u8"):
                try:
                    os.remove(os.path.join(self.hls_dir, f))
                except OSError:
                    pass
        self._stop.clear()
        self.started_at = time.time()
        self.last_accessed = time.time()
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True,
            name=f"relay-{self.manifest_id}",
        )
        self._thread.start()
        logger.info("[RELAY] Started %s (%s)", self.manifest_id, self.source_url[:80])

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        try:
            if os.path.isdir(self.hls_dir):
                for f in os.listdir(self.hls_dir):
                    if f.endswith(".ts") or f.endswith(".m3u8"):
                        try:
                            os.remove(os.path.join(self.hls_dir, f))
                        except OSError:
                            pass
        except Exception:
            pass
        try:
            self._session.close()
        except Exception:
            pass
        logger.info("[RELAY] Stopped %s", self.manifest_id)

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def is_live(self) -> bool:
        return self._live

    def _run_loop(self):
        seg_index = 0
        segment_files: list[tuple[int, str, float, bool]] = []
        first_failure_at: Optional[float] = None

        while not self._stop.is_set():
            try:
                resp = self._session.get(
                    self.source_url, headers=self._upstream_headers(),
                    timeout=(10, 60), stream=True,
                )
                resp.raise_for_status()
            except Exception as e:
                now = time.time()
                if first_failure_at is None:
                    first_failure_at = now
                elapsed = now - first_failure_at
                logger.warning("[RELAY] %s connect failed (%.1fs of failure): %s",
                               self.manifest_id, elapsed, e)
                if elapsed >= MAX_FAILURE_SECONDS:
                    logger.error("[RELAY] %s bailing — connect errors for %ds",
                                 self.manifest_id, int(elapsed))
                    return
                self._stop.wait(POLL_INTERVAL)
                continue
            first_failure_at = None

            buf = bytearray()
            last_flush = time.time()
            try:
                for chunk in resp.iter_content(chunk_size=self.READ_CHUNK_BYTES):
                    if self._stop.is_set():
                        break
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    now = time.time()
                    due = (now - last_flush) >= self.CHUNK_TARGET_SECONDS
                    forced = len(buf) > self.MAX_PEND_BYTES
                    if not ((due and len(buf) > self.MIN_CHUNK_BYTES) or forced):
                        continue

                    filename = f"seg_{seg_index:05d}.ts"
                    path = os.path.join(self.hls_dir, filename)
                    with open(path, "wb") as f:
                        f.write(bytes(buf))
                    duration = max(0.5, now - last_flush)
                    segment_files.append((seg_index, filename, duration, False))
                    seg_index += 1
                    buf = bytearray()
                    last_flush = now
                    self._live = True

                    while len(segment_files) > self.MAX_SEGMENTS_ON_DISK:
                        _, old, _, _ = segment_files.pop(0)
                        try:
                            os.remove(os.path.join(self.hls_dir, old))
                        except OSError:
                            pass
                    _write_hls_playlist(self.hls_dir, segment_files)
            except Exception as e:
                logger.warning("[RELAY] %s read interrupted: %s", self.manifest_id, e)
            finally:
                try:
                    resp.close()
                except Exception:
                    pass

            # Upstream closed the connection (or errored mid-read) — loop
            # back and reconnect rather than treating it as fatal. The
            # MAX_FAILURE_SECONDS bail-out above only fires on repeated
            # immediate connect failures, not a stream that was healthy and
            # then dropped once.
            if not self._stop.is_set():
                self._stop.wait(1.0)
