PLAYBACK_SPEED_MIN = 0.5
PLAYBACK_SPEED_MAX = 2.0
# Bilibili assigns a CDN at random. A bad host returns 403/567; a new
# extraction often lands on one that accepts the download.
BILIBILI_CDN_ATTEMPTS = 4


def clamp_playback_speed(speed: float) -> float:
    return max(PLAYBACK_SPEED_MIN, min(PLAYBACK_SPEED_MAX, speed))
