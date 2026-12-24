"""Partite.cc extractor: resolves canonical or page URLs via /api/play/grant."""

import html
import re
import time
import urllib.parse

from extractors.base import BaseExtractor, ExtractorError

DEFAULT_BASE_URL = "https://www.partite-diretta.cc"
PARTITE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)

_HLS_RE = re.compile(
    r"/hls/(?:p/[^/]+/[^/]+/)?s(\d+)/(movie|serial)/([^/?#]+)(?:/(\d+)/(\d+))?/playlist\.m3u8",
    re.IGNORECASE,
)
_PAGE_RE = re.compile(r"^/(film|serie-tv)/([^/?#]+)", re.IGNORECASE)


class PartiteExtractor(BaseExtractor):
    """Partite.cc VOD extractor backed by short-lived /api/play/grant tokens."""

    def __init__(self, request_headers: dict = None, proxies: list = None, bypass_warp: bool = False):
        super().__init__(request_headers or {}, proxies=proxies, extractor_name="partite", bypass_warp=bypass_warp)

    async def _resolve_grant_params(self, url: str, base_url: str) -> tuple[dict, str]:
        parsed = urllib.parse.urlsplit(url)
        m = _HLS_RE.search(urllib.parse.unquote(parsed.path))
        if m:
            kind, media_id, season, episode = m.group(2).lower(), m.group(3), m.group(4), m.group(5)
            if kind == "movie":
                return {"type": "movie", "id": media_id}, f"{base_url}/film/{media_id}"
            if season and episode:
                return (
                    {"type": "episode", "id": media_id, "season": season, "episode": episode},
                    f"{base_url}/serie-tv/{media_id}",
                )
            raise ExtractorError(f"Partite: missing season/episode in serial URL: {url}")

        page = _PAGE_RE.match(parsed.path or "")
        if not page:
            raise ExtractorError(f"Partite: unsupported URL: {url}")

        kind, media_id = page.group(1).lower(), page.group(2)
        if kind == "film":
            return {"type": "movie", "id": media_id}, f"{base_url}/film/{media_id}"

        qs = urllib.parse.parse_qs(parsed.query)
        req_season = (qs.get("season") or qs.get("s") or [None])[0]
        req_episode = (qs.get("episode") or qs.get("ep") or [None])[0]
        if req_season and req_episode:
            return (
                {"type": "episode", "id": media_id, "season": req_season, "episode": req_episode},
                f"{base_url}/serie-tv/{media_id}",
            )

        page_resp = await self._make_request(
            f"{base_url}/serie-tv/{media_id}",
            headers={"User-Agent": PARTITE_USER_AGENT},
        )
        raw_html = html.unescape(page_resp.text).replace("\\/", "/")
        ep_match = _HLS_RE.search(raw_html)
        if not ep_match or not ep_match.group(4) or not ep_match.group(5):
            raise ExtractorError(f"Partite: no episode playlist found on {url}")
        return (
            {
                "type": "episode",
                "id": ep_match.group(3),
                "season": ep_match.group(4),
                "episode": ep_match.group(5),
            },
            f"{base_url}/serie-tv/{media_id}",
        )

    async def extract(self, url: str, **kwargs) -> dict:
        self._apply_routing_kwargs(url, kwargs)

        parsed = urllib.parse.urlsplit(url)
        base_url = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else DEFAULT_BASE_URL
        # Links made before the site moved keep working on the new domain.
        if (parsed.hostname or "").lower().endswith("partite.cc"):
            base_url = DEFAULT_BASE_URL
        params, referer = await self._resolve_grant_params(url, base_url)
        params["_"] = str(int(time.time() * 1000))

        grant_url = f"{base_url}/api/play/grant?{urllib.parse.urlencode(params)}"
        resp = await self._make_request(
            grant_url,
            headers={
                "User-Agent": PARTITE_USER_AGENT,
                "Accept": "application/json",
                "Referer": referer,
            },
        )
        payload = resp.json() if callable(getattr(resp, "json", None)) else resp.json
        signed_path = payload.get("url") if isinstance(payload, dict) else None
        if not signed_path:
            mode = payload.get("mode") if isinstance(payload, dict) else None
            raise ExtractorError(f"Partite: play grant returned no url (mode={mode!r})")

        signed_url = urllib.parse.urljoin(base_url, str(signed_path))
        return self._result(
            signed_url,
            {
                "User-Agent": PARTITE_USER_AGENT,
                "Referer": f"{base_url}/",
            },
        )
