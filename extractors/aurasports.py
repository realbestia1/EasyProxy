"""AuraSports extractor (shared AuraSports/GuruXsports source).

aurasports.live/event/<id> -> https://hls.auraplay.cfd/live/<id>/index.m3u8
The manifest requires Referer/Origin https://clappr.embedme.cfd (403 otherwise).

gurux.sportsguru.st/watch/<id> (or /embed/<id>) ->
https://hlslatest.universaltokenforall.st/live/<id>/index.m3u8
with Referer/Origin https://clapperlatest.universaltokenforall.st/.
"""

import logging
import re
import urllib.parse

from extractors.base import BaseExtractor, ExtractorError

logger = logging.getLogger(__name__)

AURASPORTS_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
AURASPORTS_HLS_BASE = "https://hls.auraplay.cfd/live"
AURASPORTS_REFERER = "https://clappr.embedme.cfd/"
AURASPORTS_ORIGIN = "https://clappr.embedme.cfd"
GURUX_HOSTS = ("gurux.sportsguru.st", "www.gurux.sportsguru.st")
GURUX_HLS_BASE = "https://hlslatest.universaltokenforall.st/live"
GURUX_REFERER = "https://clapperlatest.universaltokenforall.st/"
GURUX_ORIGIN = "https://clapperlatest.universaltokenforall.st/"

_EVENT_RE = re.compile(r"^/event/([^/?#]+)")
_GURUX_PATH_RE = re.compile(r"^/(?:watch|embed)/([^/?#]+)")


class AuraSportsExtractor(BaseExtractor):
    """Extractor for aurasports.live/xyz/biz events and GuruXsports watch pages."""

    def __init__(self, request_headers: dict = None, proxies: list = None, bypass_warp: bool = False):
        super().__init__(request_headers or {}, proxies=proxies, extractor_name="aurasports", bypass_warp=bypass_warp)

    async def extract(self, url: str, **kwargs) -> dict:
        self._apply_routing_kwargs(url, kwargs)
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
        if host in GURUX_HOSTS:
            match = _GURUX_PATH_RE.match(path)
            event_id = urllib.parse.unquote(match.group(1)).strip() if match else ""
            if not event_id:
                raise ExtractorError(f"AuraSports: unsupported GuruXsports URL (missing /watch/<id>): {url}")
            final_url = f"{GURUX_HLS_BASE}/{event_id}/index.m3u8"
            headers = {
                "User-Agent": AURASPORTS_USER_AGENT,
                "Referer": GURUX_REFERER,
                "Origin": GURUX_ORIGIN,
                "Accept": "*/*",
            }
        else:
            match = _EVENT_RE.match(path)
            event_id = urllib.parse.unquote(match.group(1)).strip() if match else ""
            if not event_id:
                raise ExtractorError(f"AuraSports: unsupported URL (missing /event/<id>): {url}")
            final_url = f"{AURASPORTS_HLS_BASE}/{event_id}/index.m3u8"
            headers = {
                "User-Agent": AURASPORTS_USER_AGENT,
                "Referer": AURASPORTS_REFERER,
                "Origin": AURASPORTS_ORIGIN,
                "Accept": "*/*",
            }
        logger.info("AuraSports: resolved %s -> %s", url, final_url)
        return self._result(final_url, headers)
