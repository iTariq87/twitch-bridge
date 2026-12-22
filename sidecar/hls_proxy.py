#!/usr/bin/env python3
"""vaft-style HLS playlist handling for Twitch Bridge.

Idea transplanted from Morphe Twitch patches (Overhypedcat) and vaft:
when the primary live playlist carries stitched ads, serve the same
channel requested as another player type that is ad-free, stitching
segment numbering so the player sees one continuous timeline. When no
clean backup exists, strip the ad segments (player holds/pauses)
instead of showing the ad.
"""
import re
from datetime import datetime, timezone
from urllib.parse import urljoin

AD_SIGNIFIERS = ("stitched-ad", "X-TV-TWITCH-AD-", "twitch-stitched")
# Order matters: source-quality types first, 360p autoplay last resort.
BACKUP_PLAYER_TYPES = ["embed", "frontpage", "mobile_web", "site", "autoplay"]
PRIMARY_PLAYER_TYPE = "popout"


def has_ads(playlist_text):
    return any(s in playlist_text for s in AD_SIGNIFIERS)


def ad_markers(playlist_text):
    """Marker types signalling a stitched/upcoming ad break.

    Twitch announces a break before its segments play: an
    EXT-X-DATERANGE carrying SCTE35 / stitched-ad attributes, and
    EXT-X-TWITCH-PREFETCH lines for upcoming ad segments. Catching
    these lets us switch to a clean backup BEFORE Kodi has buffered
    (and shown) the first ad segments.
    """
    markers = []
    for line in playlist_text.splitlines():
        if "EXT-X-DATERANGE" in line and (
                has_ads(line) or "SCTE35" in line):
            if "daterange-scte35" not in markers:
                markers.append("daterange-scte35")
        elif line.startswith("#EXT-X-TWITCH-PREFETCH") and has_ads(line):
            if "prefetch" not in markers:
                markers.append("prefetch")
    if not markers and has_ads(playlist_text):
        markers.append("stitched-ad")
    return markers


def ad_state(playlist_text):
    """('clean'|'ad', markers). Any marker means: do not serve as-is."""
    markers = ad_markers(playlist_text)
    return ("ad" if markers else "clean"), markers


def absolutize(playlist_text, base_url):
    out = []
    for line in playlist_text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            out.append(urljoin(base_url, stripped))
        elif 'URI="' in line:
            out.append(re.sub(r'URI="([^"]+)"',
                              lambda m: 'URI="%s"' % urljoin(base_url, m.group(1)),
                              line))
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def strip_ad_segments(playlist_text):
    return strip_ad_segments_counted(playlist_text)[0]


def _parse_time(value):
    try:
        return datetime.fromisoformat(
            value.strip().strip('"').replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _daterange_windows(lines):
    """[(start_epoch, end_epoch)] for ad DATERANGEs that carry dates."""
    windows = []
    for line in lines:
        if "EXT-X-DATERANGE" not in line or not (
                has_ads(line) or "SCTE35" in line):
            continue
        attrs = dict(re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line))
        start = _parse_time(attrs.get("START-DATE", ""))
        if start is None:
            continue
        end = _parse_time(attrs.get("END-DATE", ""))
        if end is None:
            for key in ("DURATION", "PLANNED-DURATION"):
                try:
                    end = start + float(attrs[key])
                    break
                except (KeyError, ValueError):
                    pass
        windows.append((start, end if end is not None else start + 180))
    return windows


def strip_ad_segments_counted(playlist_text):
    """Remove ad segments/tags; keep content. Returns (text, removed).

    A DATERANGE can announce a *future* break while the segments after
    it are still content (cloudey 2026-12-22: legacy stripping removed
    19-23 segments, nearly the whole playlist, freezing playback).
    When PROGRAM-DATE-TIME + DATERANGE dates exist, strip only
    segments whose start falls inside an ad window. Without dates,
    fall back to the legacy daterange..discontinuity span.
    """
    lines = playlist_text.splitlines()
    windows = _daterange_windows(lines)
    has_pdt = any(l.startswith("#EXT-X-PROGRAM-DATE-TIME") for l in lines)
    dated = bool(windows and has_pdt)
    out, pending, skip_next_uri = [], [], False
    in_ad = False
    removed = 0
    seg_start = None      # epoch of next segment, from PDT + EXTINF sums
    seg_dur = 0.0
    for line in lines:
        if "EXT-X-DATERANGE" in line and (has_ads(line) or "SCTE35" in line):
            in_ad = True
            continue
        if line.startswith("#EXT-X-TWITCH-PREFETCH"):
            continue
        if line.startswith("#EXT-X-PROGRAM-DATE-TIME"):
            seg_start = _parse_time(line.split(":", 1)[1])
            pending.append(line)
            continue
        if line.startswith("#EXTINF"):
            pending.append(line)
            try:
                seg_dur = float(line[8:].split(",")[0])
            except ValueError:
                seg_dur = 0.0
            if dated and seg_start is not None:
                skip_next_uri = any(a - 1 <= seg_start < b
                                    for a, b in windows)
            else:
                skip_next_uri = in_ad
            continue
        if line.strip() and not line.startswith("#"):
            if has_ads(line):
                skip_next_uri = True
            if not skip_next_uri:
                out.extend(pending)
                out.append(line)
            else:
                removed += 1
            pending, skip_next_uri = [], False
            if seg_start is not None:
                seg_start += seg_dur
            continue
        if line.startswith("#EXT-X-DISCONTINUITY"):
            in_ad = False
        out.append(line)
    return "\n".join(out) + "\n", removed


def rewrite_media_sequence(playlist_text, sequence_offset):
    """Shift EXT-X-MEDIA-SEQUENCE by offset for timeline stitching."""
    def repl(m):
        return "#EXT-X-MEDIA-SEQUENCE:%d" % (int(m.group(1)) + sequence_offset)
    return re.sub(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", repl, playlist_text)


def media_sequence(playlist_text):
    m = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", playlist_text)
    return int(m.group(1)) if m else 0


def segment_count(playlist_text):
    return sum(1 for ln in playlist_text.splitlines()
               if ln.strip() and not ln.startswith("#"))


LIVE_WINDOW_SEGMENTS = 4
# Segments held back from the live edge. Kodi buffers what we serve,
# so an ad segment served before the next playlist poll is already
# on screen before we can switch (seen live 2026-12-19: sub-second
# ad flashes on 0.5.2 despite instant ad-switch). Holding back the
# newest segments gives detection a head start: by the time a
# segment would be served, a break it belongs to has been seen and
# the clean backup is already being served instead. Cost: a few
# seconds behind live.
HOLDBACK_SEGMENTS = 2


def trim_playlist(playlist_text, max_segments=LIVE_WINDOW_SEGMENTS,
                  holdback=HOLDBACK_SEGMENTS):
    """Keep a short window ending `holdback` segments before the
    live edge. Media sequence is advanced by dropped segments."""
    lines = playlist_text.splitlines()
    header, blocks, trailer = [], [], []
    pending = []
    seen_segment = False
    for line in lines:
        if line.strip() and not line.startswith("#"):
            blocks.append(pending + [line])
            pending = []
            seen_segment = True
        elif line.startswith("#EXT-X-ENDLIST"):
            trailer.append(line)
        elif seen_segment or line.startswith(
                ("#EXTINF", "#EXT-X-DISCONTINUITY", "#EXT-X-DATERANGE",
                 "#EXT-X-PROGRAM-DATE-TIME")):
            pending.append(line)
        else:
            header.append(line)
    if len(blocks) <= max_segments + holdback:
        holdback = max(0, len(blocks) - max_segments)
    end = len(blocks) - holdback
    dropped = max(0, end - max_segments)
    kept = [ln for block in blocks[dropped:end] for ln in block]
    text = "\n".join(header + kept + trailer) + "\n"
    return rewrite_media_sequence(text, dropped)


class Stitcher:
    """Keeps served media-sequence monotonic across upstream switches."""

    def __init__(self):
        self.upstream_id = None
        self.offset = 0
        self.last_served_end = None  # first sequence number not yet served

    def serve(self, upstream_id, playlist_text, base_url):
        text = absolutize(trim_playlist(playlist_text), base_url)
        seq = media_sequence(text)
        if upstream_id != self.upstream_id:
            if self.last_served_end is not None:
                self.offset = self.last_served_end - seq
                text = text.replace("#EXT-X-TARGETDURATION",
                                    "#EXT-X-DISCONTINUITY\n#EXT-X-TARGETDURATION", 1)
            else:
                self.offset = 0
            self.upstream_id = upstream_id
        served_seq = seq + self.offset
        self.last_served_end = served_seq + segment_count(text)
        return rewrite_media_sequence(text, self.offset)


# ------------------------------------------------------- master playlist
# Estimated variant specs so Kodi/InputStream Adaptive can show and
# switch qualities in-player. Twitch's own multivariant playlist is
# bypassed on purpose: each variant points back at this sidecar, so
# the vaft ad handling applies at every quality.
QUALITY_SPECS = {  # name -> (bandwidth bps, width, height, fps)
    "2160p60": (20000000, 3840, 2160, 60),
    "1440p60": (12000000, 2560, 1440, 60),
    "1080p60": (8000000, 1920, 1080, 60),
    "1080p": (6000000, 1920, 1080, 30),
    "720p60": (4500000, 1280, 720, 60),
    "720p": (3000000, 1280, 720, 30),
    "480p": (1500000, 852, 480, 30),
    "360p": (800000, 640, 360, 30),
    "160p": (300000, 284, 160, 30),
    "audio_only": (160000, 0, 0, 0),
}


def build_master_playlist(channel, quality_names):
    """Multivariant playlist; variant URIs are sidecar-relative."""
    names = [q for q in quality_names if q in QUALITY_SPECS]
    if not names:
        names = ["best"]
    names.sort(key=lambda q: -QUALITY_SPECS.get(q, (8000000, 0, 0, 0))[0])
    lines = ["#EXTM3U", "#EXT-X-VERSION:3"]
    for name in names:
        bandwidth, width, height, fps = QUALITY_SPECS.get(
            name, (8000000, 1920, 1080, 60))
        attrs = ['BANDWIDTH=%d' % bandwidth, 'NAME="%s"' % name]
        if width and height:
            attrs.append("RESOLUTION=%dx%d" % (width, height))
            attrs.append('CODECS="avc1.640028,mp4a.40.2"')
            if fps:
                attrs.append("FRAME-RATE=%.3f" % fps)
        else:
            attrs.append('CODECS="mp4a.40.2"')
        lines.append("#EXT-X-STREAM-INF:" + ",".join(attrs))
        lines.append("/hls/%s.m3u8?quality=%s" % (channel, name))
    return "\n".join(lines) + "\n"
