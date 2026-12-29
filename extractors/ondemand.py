"""OnDemand.st extractor (ondemand.st/channel/<slug> -> messi.damitv.st signed HLS).

The channel page is client-side: the catalog comes from /papi/tv-list and the
player iframe signs https://messi.damitv.st/c/<id>.m3u8 with /papi/ch-token
(Referer https://play.damitv.st/ required), producing ?ct=<tk>&e=<e>.
"""

import json
import logging
import re
import unicodedata
import urllib.parse

from extractors.base import BaseExtractor, ExtractorError

logger = logging.getLogger(__name__)

ONDEMAND_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
ONDEMAND_TV_LIST_URL = "https://ondemand.st/papi/tv-list"
ONDEMAND_MEDIA_ORIGIN = "https://messi.damitv.st"
ONDEMAND_PLAYER_REFERER = "https://play.damitv.st/"
ONDEMAND_PLAYER_ORIGIN = "https://play.damitv.st"

_CHANNEL_RE = re.compile(r"/channel/([^/?#]+)", re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


class OndemandExtractor(BaseExtractor):
    """Extractor for ondemand.st channels (signed HLS via play.damitv.st)."""

    def __init__(self, request_headers: dict = None, proxies: list = None, bypass_warp: bool = False):
        super().__init__(request_headers or {}, proxies=proxies, extractor_name="ondemand", bypass_warp=bypass_warp)

    @staticmethod
    def _slugify(value: str) -> str:
        text = unicodedata.normalize("NFKD", str(value or ""))
        text = text.encode("ascii", "ignore").decode("ascii").lower()
        return _NON_ALNUM_RE.sub("-", text).strip("-")

    async def _fetch_json(self, url: str, headers: dict, label: str) -> dict:
        try:
            resp = await self._make_request(url, headers=headers, retries=1)
        except Exception as exc:
            raise ExtractorError(f"OnDemand: {label} request failed: {exc}") from exc
        status = getattr(resp, "status", 0)
        if status != 200:
            raise ExtractorError(f"OnDemand: {label} returned HTTP {status}")
        try:
            payload = json.loads(getattr(resp, "text", "") or "")
        except (TypeError, ValueError) as exc:
            raise ExtractorError(f"OnDemand: invalid JSON from {label}") from exc
        if not isinstance(payload, dict):
            raise ExtractorError(f"OnDemand: invalid JSON from {label}")
        return payload

    async def _resolve_channel_id(self, slug: str) -> str:
        payload = await self._fetch_json(
            ONDEMAND_TV_LIST_URL,
            {
                "User-Agent": ONDEMAND_USER_AGENT,
                "Accept": "application/json",
                "Referer": "https://ondemand.st/",
            },
            "tv-list",
        )
        channels = payload.get("channels")
        if not isinstance(channels, list):
            raise ExtractorError("OnDemand: invalid tv-list response (missing channels)")
        matches = [
            channel for channel in channels
            if isinstance(channel, dict) and self._slugify(channel.get("name", "")) == slug
        ]
        if not matches:
            raise ExtractorError(f"OnDemand: channel not found for slug '{slug}'")
        preferred = [
            channel for channel in matches
            if str(channel.get("category") or "").strip().lower() != "admin"
            and not str(channel.get("id") or "").strip().lower().startswith("gx-")
        ]
        channel = (preferred or matches)[0]
        channel_id = str(channel.get("id") or "").strip()
        if not channel_id:
            raise ExtractorError(f"OnDemand: channel '{slug}' has no id")
        return channel_id

    async def _sign_media_url(self, media_url: str) -> str:
        parsed = urllib.parse.urlsplit(media_url)
        if not parsed.scheme or not parsed.netloc:
            raise ExtractorError(f"OnDemand: invalid media URL: {media_url}")
        origin = f"{parsed.scheme}://{parsed.netloc}"
        channel_style = (parsed.path or "").startswith(("/c/", "/dl/"))
        endpoint = "/papi/ch-token" if channel_style else "/papi/hls-token"
        param = "ct" if channel_style else "tk"

        payload = await self._fetch_json(
            f"{origin}{endpoint}",
            {
                "User-Agent": ONDEMAND_USER_AGENT,
                "Accept": "application/json",
                "Referer": ONDEMAND_PLAYER_REFERER,
                "Origin": ONDEMAND_PLAYER_ORIGIN,
            },
            "token",
        )
        token = payload.get("tk")
        if not token:
            raise ExtractorError("OnDemand: token endpoint returned no token")

        query = [
            (key, value)
            for key, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            if key not in (param, "e")
        ]
        query.append((param, str(token)))
        expiry = payload.get("e")
        if expiry not in (None, ""):
            query.append(("e", str(expiry)))
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(query), "")
        )

    async def extract(self, url: str, **kwargs) -> dict:
        self._apply_routing_kwargs(url, kwargs)
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()

        media_url = None
        if host == "play.damitv.st" and (parsed.path or "").rstrip("/") == "/player/hls":
            raw = (urllib.parse.parse_qs(parsed.query).get("url") or [""])[0].strip()
            if not raw:
                raise ExtractorError("OnDemand: player URL has no 'url' parameter")
            media_url = raw
        else:
            match = _CHANNEL_RE.search(parsed.path or "")
            if not match:
                raise ExtractorError(f"OnDemand: unsupported URL: {url}")
            slug = self._slugify(urllib.parse.unquote(match.group(1)))
            if not slug:
                raise ExtractorError(f"OnDemand: invalid channel slug in URL: {url}")
            channel_id = await self._resolve_channel_id(slug)
            media_url = f"{ONDEMAND_MEDIA_ORIGIN}/c/{channel_id}.m3u8"

        signed_url = await self._sign_media_url(media_url)
        headers = {
            "User-Agent": ONDEMAND_USER_AGENT,
            "Referer": ONDEMAND_PLAYER_REFERER,
            "Origin": ONDEMAND_PLAYER_ORIGIN,
            "Accept": "*/*",
        }
        logger.info("OnDemand: resolved %s -> %s", url, signed_url)
        return self._result(signed_url, headers)
