"""IPTV-org directory extractor (tvatlas.app / globalfreetv.com).

Both sites render channel pages from the iptv-org catalog; the stream URL is
embedded in the page HTML/scripts (possibly escaped as JSON). Extract the first
http(s) .m3u8 URL; channels with only YouTube sources have none.
"""

import html
import logging
import re
import urllib.parse

from extractors.base import BaseExtractor, ExtractorError

logger = logging.getLogger(__name__)

IPTVORG_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)

_TVATLAS_PATH_RE = re.compile(r"^/channel/[^/?#]+", re.IGNORECASE)
_GLOBALFREETV_PATH_RE = re.compile(r"^/channels/[^/?#]+", re.IGNORECASE)
_M3U8_RE = re.compile(r"https?://[^\"'\s<>]+\.m3u8[^\"'\s<>]*", re.IGNORECASE)
_UNICODE_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")


class IptvOrgExtractor(BaseExtractor):
    """Extractor for iptv-org catalog pages (TVAtlas / GlobalFreeTV)."""

    def __init__(self, request_headers: dict = None, proxies: list = None, bypass_warp: bool = False):
        super().__init__(request_headers or {}, proxies=proxies, extractor_name="iptvorg", bypass_warp=bypass_warp)

    @staticmethod
    def _normalize(text: str) -> str:
        normalized = str(text or "").replace("\\/", "/")
        normalized = _UNICODE_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), normalized)
        return html.unescape(normalized)

    async def extract(self, url: str, **kwargs) -> dict:
        self._apply_routing_kwargs(url, kwargs)
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
        if host in ("tvatlas.app", "www.tvatlas.app"):
            supported = bool(_TVATLAS_PATH_RE.match(path))
        elif host in ("globalfreetv.com", "www.globalfreetv.com"):
            supported = bool(_GLOBALFREETV_PATH_RE.match(path))
        else:
            supported = False
        if not supported:
            raise ExtractorError(f"IptvOrg: unsupported URL: {url}")

        origin = f"{parsed.scheme or 'https'}://{parsed.netloc}/"
        headers = {
            "User-Agent": IPTVORG_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": origin,
        }
        try:
            resp = await self._make_request(url, headers=headers, retries=2)
        except Exception as exc:
            raise ExtractorError(f"IptvOrg: page request failed: {exc}") from exc
        status = getattr(resp, "status", 0)
        if status != 200:
            raise ExtractorError(f"IptvOrg: page returned HTTP {status}")

        text = self._normalize(getattr(resp, "text", "") or "")
        match = _M3U8_RE.search(text)
        if not match:
            raise ExtractorError(f"IptvOrg: no m3u8 stream found at {url}")
        m3u8 = match.group(0)

        result_headers = {
            "User-Agent": IPTVORG_USER_AGENT,
            "Referer": url,
            "Accept": "*/*",
        }
        logger.info("IptvOrg: resolved %s -> %s", url, m3u8)
        return self._result(m3u8, result_headers)
