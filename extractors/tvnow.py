"""TVNow extractor (tvnow.st/watch/<slug>).

The channel page is client-side; the catalog comes from /api/channels and each
entry carries its own playback HLS URL (needs Origin https://tvnow.st).
"""

import json
import logging
import re
import urllib.parse

from extractors.base import BaseExtractor, ExtractorError

logger = logging.getLogger(__name__)

TVNOW_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
TVNOW_API_URL = "https://tvnow.st/api/channels"
TVNOW_REFERER = "https://tvnow.st/"
TVNOW_ORIGIN = "https://tvnow.st"

_WATCH_RE = re.compile(r"/watch/([^/?#]+)", re.IGNORECASE)


class TVNowExtractor(BaseExtractor):
    """Extractor for tvnow.st watch pages."""

    def __init__(self, request_headers: dict = None, proxies: list = None, bypass_warp: bool = False):
        super().__init__(request_headers or {}, proxies=proxies, extractor_name="tvnow", bypass_warp=bypass_warp)

    async def _fetch_channels(self) -> list:
        headers = {
            "User-Agent": TVNOW_USER_AGENT,
            "Accept": "application/json",
            "Referer": TVNOW_REFERER,
        }
        try:
            resp = await self._make_request(TVNOW_API_URL, headers=headers, retries=2)
        except Exception as exc:
            raise ExtractorError(f"TVNow: channels request failed: {exc}") from exc
        status = getattr(resp, "status", 0)
        if status != 200:
            raise ExtractorError(f"TVNow: channels returned HTTP {status}")
        try:
            payload = json.loads(getattr(resp, "text", "") or "")
        except (TypeError, ValueError) as exc:
            raise ExtractorError("TVNow: invalid JSON from channels") from exc
        channels = payload.get("channels") if isinstance(payload, dict) else None
        return channels if isinstance(channels, list) else []

    async def extract(self, url: str, **kwargs) -> dict:
        self._apply_routing_kwargs(url, kwargs)
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        if host not in ("tvnow.st", "www.tvnow.st"):
            raise ExtractorError(f"TVNow: unsupported URL: {url}")
        match = _WATCH_RE.search(parsed.path or "")
        if not match:
            raise ExtractorError(f"TVNow: missing channel slug in URL: {url}")
        slug = urllib.parse.unquote(match.group(1)).strip()
        if not slug:
            raise ExtractorError(f"TVNow: missing channel slug in URL: {url}")

        channels = await self._fetch_channels()
        channel = None
        for item in channels:
            if isinstance(item, dict) and str(item.get("slug") or "").strip() == slug:
                channel = item
                break
        if channel is None:
            raise ExtractorError(f"TVNow: channel not found for slug '{slug}'")
        playback = str(channel.get("playback") or "").strip()
        if not playback.startswith(("http://", "https://")):
            raise ExtractorError(f"TVNow: channel '{slug}' has no playback URL")

        headers = {
            "User-Agent": TVNOW_USER_AGENT,
            "Referer": TVNOW_REFERER,
            "Origin": TVNOW_ORIGIN,
            "Accept": "*/*",
        }
        logger.info("TVNow: resolved %s -> %s", url, playback)
        return self._result(playback, headers)
