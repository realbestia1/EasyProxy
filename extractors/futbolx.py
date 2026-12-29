"""FutbolX extractor (futbol-x.xyz / futbol-x.top live events).

/live/<uri_name> -> /api/stream categories -> /api/<category>.json events
-> per-stream resolution: relative /api/primcast?.. or direct http(s) URL with a
best-effort /api/token.js lookup (flussonic/bunny tokenized URLs).
"""

import json
import logging
import re
import urllib.parse

from extractors.base import BaseExtractor, ExtractorError

logger = logging.getLogger(__name__)

FUTBOLX_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
FUTBOLX_SITE = "https://www.futbol-x.xyz"

_LIVE_RE = re.compile(r"^/live/([^/?#]+)")


class FutbolXExtractor(BaseExtractor):
    """Extractor for futbol-x.xyz/top live events."""

    def __init__(self, request_headers: dict = None, proxies: list = None, bypass_warp: bool = False):
        super().__init__(request_headers or {}, proxies=proxies, extractor_name="futbolx", bypass_warp=bypass_warp)

    async def _fetch_json(self, url: str, headers: dict, label: str, retries: int = 1):
        try:
            resp = await self._make_request(url, headers=headers, retries=retries)
        except Exception as exc:
            raise ExtractorError(f"FutbolX: {label} request failed: {exc}") from exc
        status = getattr(resp, "status", 0)
        if status != 200:
            raise ExtractorError(f"FutbolX: {label} returned HTTP {status}")
        try:
            return json.loads(getattr(resp, "text", "") or "")
        except (TypeError, ValueError) as exc:
            raise ExtractorError(f"FutbolX: invalid JSON from {label}") from exc

    @staticmethod
    def _find_event(node, target: str):
        if isinstance(node, dict):
            if str(node.get("uri_name") or "").strip() == target:
                return node
            for value in node.values():
                found = FutbolXExtractor._find_event(value, target)
                if found is not None:
                    return found
        elif isinstance(node, list):
            for item in node:
                found = FutbolXExtractor._find_event(item, target)
                if found is not None:
                    return found
        return None

    async def _find_event_streams(self, target: str, headers: dict) -> list:
        payload = await self._fetch_json(f"{FUTBOLX_SITE}/api/stream", headers, "stream categories")
        categories = payload.get("categories") if isinstance(payload, dict) else None
        if isinstance(categories, dict):
            category_items = list(categories.values())
        elif isinstance(categories, list):
            category_items = categories
        else:
            raise ExtractorError("FutbolX: invalid stream categories response (missing categories)")
        if not category_items:
            raise ExtractorError("FutbolX: no stream categories available")

        for category in category_items:
            if isinstance(category, dict):
                name = str(
                    category.get("slug") or category.get("id") or
                    category.get("name") or category.get("key") or ""
                ).strip()
            else:
                name = str(category or "").strip()
            if not name:
                continue
            try:
                cat_payload = await self._fetch_json(
                    f"{FUTBOLX_SITE}/api/{urllib.parse.quote(name, safe='')}.json",
                    headers,
                    f"category {name}",
                )
            except ExtractorError as exc:
                logger.debug("FutbolX: %s", exc)
                continue
            event = self._find_event(cat_payload, target)
            if event is not None:
                streams = event.get("streams")
                if isinstance(streams, list):
                    return streams
                return []
        raise ExtractorError(f"FutbolX: event '{target}' not found")

    async def _resolve_primcast(self, relative_url: str, event_headers: dict, errors: list) -> str:
        url = urllib.parse.urljoin(f"{FUTBOLX_SITE}/", relative_url)
        try:
            payload = await self._fetch_json(url, event_headers, "primcast")
        except ExtractorError as exc:
            errors.append(str(exc))
            return ""
        if not isinstance(payload, dict) or payload.get("success") is not True:
            errors.append("primcast: unsuccessful response")
            return ""
        stream_url = str(payload.get("url") or "").strip()
        if not stream_url:
            errors.append("primcast: response has no url")
            return ""
        return stream_url

    async def _token_url(self, stream_url: str, event_headers: dict) -> str:
        parsed = urllib.parse.urlsplit(stream_url)
        query = urllib.parse.urlencode({
            "path": parsed.path or "",
            "sourceHost": parsed.hostname or "",
            "expires": 900,
        })
        token_endpoint = f"{FUTBOLX_SITE}/api/token.js?{query}"
        try:
            resp = await self._make_request(token_endpoint, headers=event_headers, retries=1)
        except Exception:
            return stream_url
        if getattr(resp, "status", 0) != 200:
            return stream_url
        try:
            payload = json.loads(getattr(resp, "text", "") or "")
        except (TypeError, ValueError):
            return stream_url
        if not isinstance(payload, dict) or payload.get("success") is not True:
            return stream_url
        if payload.get("tokenRequired") is True:
            provider = str(payload.get("provider") or "").lower()
            tokenized = str(payload.get("url") or "").strip()
            if provider in ("flussonic", "bunny") and tokenized:
                return tokenized
        return stream_url

    async def extract(self, url: str, **kwargs) -> dict:
        self._apply_routing_kwargs(url, kwargs)
        parsed = urllib.parse.urlsplit(url)
        match = _LIVE_RE.match(parsed.path or "")
        uri_name = urllib.parse.unquote(match.group(1)).strip() if match else ""
        if not uri_name:
            raise ExtractorError(f"FutbolX: unsupported URL (missing /live/<uri_name>): {url}")

        event_headers = {
            "User-Agent": FUTBOLX_USER_AGENT,
            "Referer": url,
            "Origin": FUTBOLX_SITE,
            "Accept": "application/json",
        }
        streams = await self._find_event_streams(uri_name, event_headers)

        errors = []
        final_url = ""
        for stream in streams:
            if not isinstance(stream, dict):
                continue
            stream_url = str(stream.get("url") or "").strip()
            if not stream_url:
                continue
            if stream_url.startswith("/api/primcast") or "primcast" in stream_url and not stream_url.startswith(("http://", "https://")):
                resolved = await self._resolve_primcast(stream_url, event_headers, errors)
                if resolved:
                    final_url = resolved
                    break
                continue
            if stream_url.startswith(("http://", "https://")):
                final_url = await self._token_url(stream_url, event_headers)
                break

        if not final_url:
            detail = f" ({'; '.join(errors)})" if errors else ""
            raise ExtractorError(f"FutbolX: no playable stream found for '{uri_name}'{detail}")

        headers = {
            "User-Agent": FUTBOLX_USER_AGENT,
            "Referer": url,
            "Origin": FUTBOLX_SITE,
            "Accept": "*/*",
        }
        logger.info("FutbolX: resolved %s -> %s", url, final_url)
        return self._result(final_url, headers)
