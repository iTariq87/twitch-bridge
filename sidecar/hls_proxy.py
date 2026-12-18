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
from urllib.parse import urljoin

AD_SIGNIFIERS = ("stitched-ad", "X-TV-TWITCH-AD-", "twitch-stitched")
# Order matters: source-quality types first, 360p autoplay last resort.
BACKUP_PLAYER_TYPES = ["embed", "popout", "mobile_web", "site", "autoplay"]
PRIMARY_PLAYER_TYPE = "popout"


def has_ads(playlist_text):
    return any(s in playlist_text for s in AD_SIGNIFIERS)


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
    """Remove ad segments and their tags; keep content segments."""
    lines = playlist_text.splitlines()
    out, pending, skip_next_uri = [], [], False
    in_ad = False
    for line in lines:
        if "EXT-X-DATERANGE" in line and has_ads(line):
            in_ad = True
            continue
        if line.startswith("#EXT-X-TWITCH-PREFETCH"):
            continue
        if line.startswith("#EXTINF"):
            pending = [line]
            skip_next_uri = in_ad
            continue
        if line.strip() and not line.startswith("#"):
            if not skip_next_uri:
                out.extend(pending)
                out.append(line)
            pending, skip_next_uri = [], False
            continue
        if line.startswith("#EXT-X-DISCONTINUITY"):
            in_ad = False
        out.append(line)
    return "\n".join(out) + "\n"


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


class Stitcher:
    """Keeps served media-sequence monotonic across upstream switches."""

    def __init__(self):
        self.upstream_id = None
        self.offset = 0
        self.last_served_end = None  # first sequence number not yet served

    def serve(self, upstream_id, playlist_text, base_url):
        text = absolutize(playlist_text, base_url)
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
