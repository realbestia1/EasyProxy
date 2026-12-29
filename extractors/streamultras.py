"""StreamUltras extractor (streamultrashq.com live-tv channels).

/live-tv/<channel>/ page -> hosting/player.php?... iframe -> play*.streamultrashq.com
HLS manifest inside the player HTML/JSON.
"""

import html
import logging
import re
import urllib.parse

from extractors.base import BaseExtractor, ExtractorError

logger = logging.getLogger(__name__)

STREAMULTRAS_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
STREAMULTRAS_REFERER = "https://streamultrashq.com/"

_PLAYER_URL_RE = re.compile(
    r"(?:https?://(?:www\.)?streamultrashq\.com)?/?hosting/player\.php\?[^\"'\s<>]+",
    re.IGNORECASE,
)
_HLS_RE = re.compile(
    r"https://play\d*\.streamultrashq\.com/live/[^\"'\s]+/index\.m3u8",
    re.IGNORECASE,
)


class StreamultrasExtractor(BaseExtractor):
    """Extractor for streamultrashq.com live-tv pages."""

    def __init__(self, request_headers: dict = None, proxies: list = None, bypass_warp: bool = False):
        super().__init__(request_headers or {}, proxies=proxies, extractor_name="streamultras", bypass_warp=bypass_warp)

    async def _get_text(self, url: str, headers: dict, label: str) -> str:
        try:
            resp = await self._make_request(url, headers=headers, retries=2)
        except Exception as exc:
            raise ExtractorError(f"StreamUltras: {label} request failed: {exc}") from exc
        status = getattr(resp, "status", 0)
        if status != 200:
            raise ExtractorError(f"StreamUltras: {label} returned HTTP {status}")
        return getattr(resp, "text", "") or ""

    async def extract(self, url: str, **kwargs) -> dict:
        self._apply_routing_kwargs(url, kwargs)
        parsed = urllib.parse.urlsplit(url)
        path = (parsed.path or "").lower()

        if path.startswith("/hosting/player.php"):
            player_url = url
            page_url = STREAMULTRAS_REFERER
        elif "/live-tv/" in path:
            page_url = url
            page_headers = {
                "User-Agent": STREAMULTRAS_USER_AGENT,
                "Referer": STREAMULTRAS_REFERER,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
            page_html = await self._get_text(page_url, page_headers, "page")
            normalized = html.unescape(page_html).replace("\\/", "/")
            match = _PLAYER_URL_RE.search(normalized)
            if not match:
                raise ExtractorError(f"StreamUltras: no player URL found on page: {url}")
            raw_player = match.group(0)
            if raw_player.startswith(("http://", "https://")):
                player_url = raw_player
            else:
                origin = f"{parsed.scheme or 'https'}://{parsed.netloc}/"
                player_url = urllib.parse.urljoin(origin, raw_player.lstrip("/"))
        else:
            raise ExtractorError(f"StreamUltras: unsupported URL: {url}")

        player_headers = {
            "User-Agent": STREAMULTRAS_USER_AGENT,
            "Referer": page_url,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        player_html = await self._get_text(player_url, player_headers, "player")
        normalized = html.unescape(player_html).replace("\\/", "/")
        match = _HLS_RE.search(normalized)
        if not match:
            raise ExtractorError(f"StreamUltras: no HLS stream found in player: {player_url}")
        m3u8 = html.unescape(match.group(0))
        headers = {
            "User-Agent": STREAMULTRAS_USER_AGENT,
            "Referer": STREAMULTRAS_REFERER,
            "Accept": "*/*",
        }
        logger.info("StreamUltras: resolved %s -> %s", url, m3u8)
        return self._result(m3u8, headers)
