PLAYBACK_SPEED_MIN = 0.5
PLAYBACK_SPEED_MAX = 2.0
# Bilibili assigns a CDN at random. A bad host returns 403/567; a new
# extraction often lands on one that accepts the download.
BILIBILI_CDN_ATTEMPTS = 4
# Ordinary upos hosts accept one another's signed path. Overseas edges and
# Akamai often have no cache, and mirrorcosov answers HTTP 567.
BILIBILI_MAINLAND_HOSTS = (
    "upos-sz-mirrorali.bilivideo.com",
    "upos-sz-mirrorhw.bilivideo.com",
    "upos-sz-mirrorbos.bilivideo.com",
    "upos-sz-mirror08c.bilivideo.com",
    "upos-sz-mirrorbd.bilivideo.com",
    "upos-sz-mirror14b.bilivideo.com",
    "upos-sz-estgoss.bilivideo.com",
    "upos-sz-mirrorcos.bilivideo.com",
    "upos-sz-mirrorcoso1.bilivideo.com",
)
BILIBILI_OVERSEAS_HOSTS = (
    "upos-sz-mirrorcosov.bilivideo.com",
    "upos-sz-mirroraliov.bilivideo.com",
    "cn-hk-eq-01-01.bilivideo.com",
    "cn-hk-eq-01-03.bilivideo.com",
)
BILIBILI_ARIA2_CONNECTIONS = 8
# How long a socket may sit with no bytes. A live CDN keeps sending, so a
# dead host is dropped quickly instead of blocking the next node.
BILIBILI_RANGE_PROBE_TIMEOUT = 8
BILIBILI_RANGE_CHUNK_TIMEOUT = 15


def clamp_playback_speed(speed: float) -> float:
    return max(PLAYBACK_SPEED_MIN, min(PLAYBACK_SPEED_MAX, speed))
