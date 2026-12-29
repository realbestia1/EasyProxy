"""ppv.st -> HLS extractor.

ppv.st serves its channels from an embed host (``taifood-blog.asia``) whose
player decrypts the CDN URL with a wasm module (``gasm.wasm``). The work is
done by the headless runner in ``scripts/ppv_runner.mjs``: ppv API -> embed
``/fetch`` -> wasm decrypt -> ``*.indianservers.st/secure/.../index.m3u8``.
"""

import json
import logging
import os
import re
import unicodedata
import urllib.parse
from typing import Any

from extractors.base import BaseExtractor, ExtractorError
from extractors.node_runner import run_node_runner
from services.ppv_bridge import bridge_manifest_url, ensure_bridge
from services.socks_bridge import get_http_bridge_for_proxy

logger = logging.getLogger(__name__)

_RUNNER = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "scripts",
    "ppv_runner.mjs",
)

_SPORTONTV_HOSTS = ("sportontv.stream", "www.sportontv.stream")
_REEDSTREAMS_HOSTS = (
    "reedstreams.pk", "reedstreams.st", "reedstreams.link", "reedstreams.to",
    "www.reedstreams.pk", "www.reedstreams.st", "www.reedstreams.link", "www.reedstreams.to",
)
_REED_PATH_RE = re.compile(r"^/(?:watch|match)/([^/?#]+)", re.IGNORECASE)
_STREAM_SUFFIX_RE = re.compile(r"^(.*)--stream-(\d+)$", re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


class PPVExtractor(BaseExtractor):
    """Resolve ``ppv.st/live/<uri>`` pages to a playable HLS URL."""

    # wasm decrypt + API failover are slow (the runner alone allows ~30s).
    REQUEST_TIMEOUT_TOTAL = 90

    def __init__(self, request_headers: dict | None = None, proxies: list | None = None, bypass_warp: bool = False):
        super().__init__(request_headers or {}, proxies=proxies, extractor_name="ppv", bypass_warp=bypass_warp)
        self.mediaflow_endpoint = "hls_manifest_proxy"

    async def _fetch_json(self, url: str, headers: dict, label: str):
        try:
            resp = await self._make_request(url, headers=headers, retries=2)
        except Exception as exc:
            raise ExtractorError(f"PPV: {label} request failed: {exc}") from exc
        status = getattr(resp, "status", 0)
        if status != 200:
            raise ExtractorError(f"PPV: {label} returned HTTP {status}")
        try:
            return json.loads(getattr(resp, "text", "") or "")
        except (TypeError, ValueError) as exc:
            raise ExtractorError(f"PPV: invalid JSON from {label}") from exc

    @staticmethod
    def _is_embed_url(value: str) -> bool:
        try:
            parsed = urllib.parse.urlsplit(str(value or "").strip())
        except ValueError:
            return False
        return (
            parsed.scheme in ("http", "https")
            and bool(parsed.netloc)
            and (parsed.path or "").startswith("/embed/")
        )

    @staticmethod
    def _slugify(value) -> str:
        text = unicodedata.normalize("NFKD", str(value or ""))
        text = text.encode("ascii", "ignore").decode("ascii").lower()
        return _NON_ALNUM_RE.sub("-", text).strip("-")

    @staticmethod
    def _reed_events(payload):
        events = payload
        if isinstance(payload, dict):
            events = payload.get("matches")
            if events is None:
                events = payload.get("streams")
        if isinstance(events, dict):
            events = list(events.values())
        return events if isinstance(events, list) else []

    async def _resolve_sportontv(self, url: str, parsed) -> str:
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        legacy = (query.get("url") or [""])[0].strip()
        if self._is_embed_url(legacy):
            return legacy
        share_id = (query.get("id") or [""])[0].strip()
        if not share_id:
            raise ExtractorError("PPV: SportOnTV player URL missing id/url parameter")

        stream_index = 0
        slug = share_id
        match = _STREAM_SUFFIX_RE.match(share_id)
        if match:
            slug = match.group(1)
            stream_index = max(0, int(match.group(2)) - 1)
        target_slug = self._slugify(slug)

        headers = {
            "User-Agent": self.base_headers["User-Agent"],
            "Accept": "application/json",
            "Referer": f"{parsed.scheme or 'https'}://{parsed.netloc}/",
        }
        payload = await self._fetch_json("https://api.ppv.st/api/streams", headers, "SportOnTV streams")
        categories = payload.get("streams") if isinstance(payload, dict) else payload
        if not isinstance(categories, list):
            categories = []
        matches = []
        for category in categories:
            if isinstance(category, dict) and isinstance(category.get("streams"), list):
                matches.extend(item for item in category["streams"] if isinstance(item, dict))
            elif isinstance(category, dict):
                matches.append(category)

        found = None
        for item in matches:
            candidate = (
                item.get("uri_name") or item.get("uriName") or item.get("name") or
                item.get("title") or item.get("id") or ""
            )
            if self._slugify(candidate) == target_slug:
                found = item
                break
        if found is None:
            raise ExtractorError(f"PPV: SportOnTV event '{slug}' not found")

        urls = []

        def _add(raw):
            value = str(raw or "").strip()
            if value and value not in urls:
                urls.append(value)

        _add(found.get("embedUrl") or found.get("iframe") or "")
        for key in ("streams", "substreams"):
            items = found.get(key)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict) or item.get("enabled") is False:
                    continue
                _add(item.get("embedUrl") or item.get("iframe") or "")
        if stream_index >= len(urls):
            raise ExtractorError(f"PPV: SportOnTV stream index {stream_index} out of range for '{slug}'")
        chosen = urls[stream_index]
        if not self._is_embed_url(chosen):
            raise ExtractorError(f"PPV: SportOnTV resolved URL is not an /embed/ URL: {chosen}")
        return chosen

    async def _resolve_reedstreams(self, url: str, parsed) -> str:
        match = _REED_PATH_RE.match(parsed.path or "")
        if not match:
            raise ExtractorError(f"PPV: Reedstreams URL missing /watch/<id>: {url}")
        target_id = urllib.parse.unquote(match.group(1)).strip()
        headers = {
            "User-Agent": self.base_headers["User-Agent"],
            "Accept": "application/json",
            "Referer": f"{parsed.scheme or 'https'}://{parsed.netloc}/",
        }
        events = []
        for endpoint in (
            "https://api.reedstreams.link/api/matches/all",
            "https://api.reedstreams.link/api/matches/live/popular",
        ):
            try:
                payload = await self._fetch_json(endpoint, headers, "Reedstreams matches")
            except ExtractorError as exc:
                logger.debug("PPV: %s", exc)
                continue
            events = self._reed_events(payload)
            if events:
                break
        if not events:
            raise ExtractorError("PPV: Reedstreams matches API unavailable or empty")
        found = None
        for event in events:
            if isinstance(event, dict) and str(event.get("id") or "").strip() == target_id:
                found = event
                break
        if found is None:
            raise ExtractorError(f"PPV: Reedstreams event '{target_id}' not found")
        sources = found.get("sources")
        first = sources[0] if isinstance(sources, list) and sources and isinstance(sources[0], dict) else {}
        embed = str(first.get("embedUrl") or first.get("url") or "").strip()
        if not self._is_embed_url(embed):
            raise ExtractorError(f"PPV: Reedstreams embed URL missing/invalid for '{target_id}'")
        return embed

    async def _resolve_site_embed(self, url: str) -> str:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()
        if host in _SPORTONTV_HOSTS and path in ("/player.html", "/new3/player.html"):
            resolved = await self._resolve_sportontv(url, parsed)
            logger.info("PPV: SportOnTV resolved %s -> %s", url, resolved)
            return resolved
        if host in _REEDSTREAMS_HOSTS and _REED_PATH_RE.match(parsed.path or ""):
            resolved = await self._resolve_reedstreams(url, parsed)
            logger.info("PPV: Reedstreams resolved %s -> %s", url, resolved)
            return resolved
        return url

    async def extract(self, url: str, **kwargs) -> dict[str, Any]:
        self._apply_routing_kwargs(url, kwargs)
        url = await self._resolve_site_embed(url)
        proxy = await self._resolve_proxy(url)
        runner_proxy = await get_http_bridge_for_proxy(proxy)
        if proxy and not runner_proxy:
            raise ExtractorError(f"PPV: failed to create HTTP bridge for proxy ({proxy})")

        env = dict(os.environ)
        if runner_proxy:
            env["PPV_PROXY"] = str(runner_proxy)
        else:
            env.pop("PPV_PROXY", None)
        if kwargs.get("background_refresh") or kwargs.get("force_refresh"):
            env["PPV_DEBUG"] = "1"

        data = await run_node_runner(_RUNNER, [url], env, timeout=60, label="PPV")

        m3u8 = data.get("m3u8")
        embed_origin = data.get("embedOrigin")
        embed_path = data.get("embedPath")
        if not m3u8 or not embed_origin or not embed_path:
            raise ExtractorError("PPV: resolver returned no playable URL")

        # The CDN playlist/segments want the embed page as referer.
        referer = f"{embed_origin}/embed/{embed_path}"
        headers = {
            "User-Agent": self.base_headers["User-Agent"],
            "Referer": referer,
            "Origin": embed_origin,
        }

        # The CDN 403s every non-Node TLS stack, so playback goes through the
        # local Node bridge that rewrites playlists and serves the segments.
        try:
            base = await ensure_bridge()
            # The bridge must egress from the same IP the token was minted for.
            destination = bridge_manifest_url(base, m3u8, referer, proxy=runner_proxy)
        except Exception as exc:
            logger.warning("PPV: bridge unavailable (%s), returning CDN url", exc)
            destination = m3u8

        logger.info("PPV extracted: %s", m3u8[:90])
        return self._result(destination, headers)
