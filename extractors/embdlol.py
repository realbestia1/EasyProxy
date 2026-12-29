"""Embdlol / RealEmbeds extractor.

Covers the embdlol.st/realembeds.xyz embed source and its wrappers:
- embdlol.st/embed/<uuid>, realembeds.xyz/embed/<uuid>
- pitsport.st/programs/<id> (API /api/v1/programs/<id>, fallback /play page)
- guidetv.live / livelive24.st #/match/<key> or /match/<key> via /api/matches.json

Resolution: POST https://api.embdlol.st/watch {"watchId": uuid} -> {"url": ...m3u8}
"""

import json
import logging
import re
import unicodedata
import urllib.parse

from extractors.base import BaseExtractor, ExtractorError

logger = logging.getLogger(__name__)

EMBDLOL_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
EMBDLOL_WATCH_URL = "https://api.embdlol.st/watch"
EMBDLOL_REFERER = "https://embdlol.st/"
EMBDLOL_ORIGIN = "https://embdlol.st"
PITSPORT_BASE = "https://pitsport.st"

_EMBED_RE = re.compile(r"/embed/([^/?#]+)", re.IGNORECASE)
_EMBED_URL_SEARCH_RE = re.compile(
    r"https?://(?:www\.)?(?:embdlol\.st|realembeds\.xyz)/embed/[^\"'\s<>\\]+",
    re.IGNORECASE,
)
_PITSPORT_PROGRAM_RE = re.compile(r"/programs/([^/?#]+)", re.IGNORECASE)
_MATCH_KEY_RE = re.compile(r"/match/([^/?#]+)", re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


class EmbdlolExtractor(BaseExtractor):
    """Extractor for embdlol/realembeds embeds (and PitSport/GuideTV/Live24 wrappers)."""

    def __init__(self, request_headers: dict = None, proxies: list = None, bypass_warp: bool = False):
        super().__init__(request_headers or {}, proxies=proxies, extractor_name="embdlol", bypass_warp=bypass_warp)

    @staticmethod
    def _slugify(value: str) -> str:
        text = unicodedata.normalize("NFKD", str(value or ""))
        text = text.encode("ascii", "ignore").decode("ascii").lower()
        return _NON_ALNUM_RE.sub("-", text).strip("-")

    @staticmethod
    def _uuid_from_url(value: str) -> str:
        match = _EMBED_RE.search(str(value or ""))
        if not match:
            raise ExtractorError(f"Embdlol: no embed uuid in URL: {value}")
        return match.group(1)

    @staticmethod
    def _uuid_from_text(text: str) -> str:
        normalized = str(text or "").replace("\\/", "/")
        match = _EMBED_URL_SEARCH_RE.search(normalized) or _EMBED_RE.search(normalized)
        if not match:
            return ""
        uuid_match = _EMBED_RE.search(match.group(0))
        return uuid_match.group(1) if uuid_match else ""

    @staticmethod
    def _embed_url_from_program(payload) -> str:
        if not isinstance(payload, dict):
            return ""
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        videos = data.get("videos")
        if isinstance(videos, list):
            for video in videos:
                if isinstance(video, dict):
                    url = str(video.get("embedUrl") or "").strip()
                    if url:
                        return url
        video = data.get("video")
        if isinstance(video, dict):
            url = str(video.get("embedUrl") or "").strip()
            if url:
                return url
        return ""

    async def _resolve_pitsport(self, program_id: str) -> str:
        api_url = f"{PITSPORT_BASE}/api/v1/programs/{program_id}"
        api_headers = {
            "User-Agent": EMBDLOL_USER_AGENT,
            "Accept": "application/json",
            "Referer": f"{PITSPORT_BASE}/",
        }
        try:
            resp = await self._make_request(api_url, headers=api_headers, retries=1)
            status = getattr(resp, "status", 0)
            if status == 200:
                payload = json.loads(getattr(resp, "text", "") or "")
                embed_url = self._embed_url_from_program(payload)
                if embed_url:
                    return self._uuid_from_url(embed_url)
        except Exception as exc:
            logger.debug("Embdlol: pitsport API failed for %s: %s", program_id, exc)

        play_url = f"{PITSPORT_BASE}/programs/{program_id}/play"
        play_headers = {
            "User-Agent": EMBDLOL_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": f"{PITSPORT_BASE}/",
        }
        try:
            resp = await self._make_request(play_url, headers=play_headers, retries=1)
        except Exception as exc:
            raise ExtractorError(f"Embdlol: pitsport program {program_id} fetch failed: {exc}") from exc
        status = getattr(resp, "status", 0)
        if status != 200:
            raise ExtractorError(f"Embdlol: pitsport program {program_id} play page returned HTTP {status}")
        uuid = self._uuid_from_text(getattr(resp, "text", "") or "")
        if not uuid:
            raise ExtractorError(f"Embdlol: no embed found for pitsport program {program_id}")
        return uuid

    async def _resolve_match(self, url: str, key: str) -> str:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if not host:
            raise ExtractorError(f"Embdlol: invalid match URL: {url}")
        api_url = f"https://{host}/api/matches.json"
        headers = {
            "User-Agent": EMBDLOL_USER_AGENT,
            "Accept": "application/json",
            "Referer": f"https://{host}/",
        }
        try:
            resp = await self._make_request(api_url, headers=headers, retries=1)
        except Exception as exc:
            raise ExtractorError(f"Embdlol: matches request failed for {host}: {exc}") from exc
        status = getattr(resp, "status", 0)
        if status != 200:
            raise ExtractorError(f"Embdlol: {host} matches.json returned HTTP {status}")
        try:
            payload = json.loads(getattr(resp, "text", "") or "")
        except (TypeError, ValueError) as exc:
            raise ExtractorError(f"Embdlol: invalid JSON from {host} matches.json") from exc
        if isinstance(payload, list):
            matches = payload
        elif isinstance(payload, dict) and isinstance(payload.get("matches"), list):
            matches = payload["matches"]
        else:
            raise ExtractorError(f"Embdlol: invalid matches.json response from {host}")

        key_slug = self._slugify(key)
        found = None
        for match in matches:
            if not isinstance(match, dict):
                continue
            match_id = str(match.get("match_id") or match.get("id") or "").strip()
            if match_id and (match_id == key or self._slugify(match_id) == key_slug):
                found = match
                break
            name = str(match.get("name") or match.get("title") or "").strip()
            if name and self._slugify(name) == key_slug:
                found = match
                break
        if found is None:
            raise ExtractorError(f"Embdlol: match '{key}' not found on {host}")
        streams = found.get("streams") or []
        first_url = ""
        if isinstance(streams, list):
            for stream in streams:
                if isinstance(stream, dict):
                    candidate = str(stream.get("url") or "").strip()
                elif isinstance(stream, str):
                    candidate = stream.strip()
                else:
                    candidate = ""
                if candidate:
                    first_url = candidate
                    break
        if not first_url:
            raise ExtractorError(f"Embdlol: match '{key}' has no streams")
        return self._uuid_from_url(first_url)

    async def _watch(self, uuid: str) -> str:
        headers = {
            "User-Agent": EMBDLOL_USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Referer": EMBDLOL_REFERER,
            "Origin": EMBDLOL_ORIGIN,
        }
        try:
            resp = await self._make_request(
                EMBDLOL_WATCH_URL, method="POST", headers=headers, retries=2,
                json={"watchId": uuid},
            )
        except Exception as exc:
            raise ExtractorError(f"Embdlol: watch request failed: {exc}") from exc
        status = getattr(resp, "status", 0)
        if status != 200:
            raise ExtractorError(f"Embdlol: watch returned HTTP {status}")
        try:
            payload = json.loads(getattr(resp, "text", "") or "")
        except (TypeError, ValueError) as exc:
            raise ExtractorError("Embdlol: invalid JSON from watch") from exc
        stream_url = ""
        if isinstance(payload, dict):
            stream_url = str(payload.get("url") or "").strip()
        if not stream_url:
            raise ExtractorError("Embdlol: watch response has no url")
        return stream_url

    async def extract(self, url: str, **kwargs) -> dict:
        self._apply_routing_kwargs(url, kwargs)
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        raw = str(url or "")
        path = parsed.path or ""

        if host == "pitsport.st" or _PITSPORT_PROGRAM_RE.search(path):
            match = _PITSPORT_PROGRAM_RE.search(path)
            if not match:
                raise ExtractorError(f"Embdlol: unsupported URL: {url}")
            uuid = await self._resolve_pitsport(urllib.parse.unquote(match.group(1)))
        elif host in ("embdlol.st", "realembeds.xyz"):
            match = _EMBED_RE.search(path)
            if not match:
                raise ExtractorError(f"Embdlol: missing embed uuid in URL: {url}")
            uuid = match.group(1)
        elif host in ("guidetv.live", "livelive24.st") or _MATCH_KEY_RE.search(raw):
            match = _MATCH_KEY_RE.search(raw)
            if not match:
                raise ExtractorError(f"Embdlol: unsupported URL: {url}")
            uuid = await self._resolve_match(raw, urllib.parse.unquote(match.group(1)))
        else:
            match = _EMBED_RE.search(path)
            if not match:
                raise ExtractorError(f"Embdlol: unsupported URL: {url}")
            uuid = match.group(1)

        stream_url = await self._watch(uuid)
        headers = {
            "User-Agent": EMBDLOL_USER_AGENT,
            "Referer": EMBDLOL_REFERER,
            "Origin": EMBDLOL_ORIGIN,
            "Accept": "*/*",
        }
        logger.info("Embdlol: resolved %s -> %s", url, stream_url)
        return self._result(stream_url, headers)
