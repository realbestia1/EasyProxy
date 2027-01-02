import services.proxy_shared as _shared
from services.proxy_shared import (
    logger,
    check_password,
    web,
    BYPASS_WARP_CONTEXT,
    BYPASS_PROXIES_CONTEXT,
    SELECTED_PROXY_CONTEXT,
    STRICT_PROXY_CONTEXT,
    get_public_base_url,
    get_extractor_routing_overrides,
    request_log_context,
    safe_log_route,
)
import config_store
import asyncio
import base64
import itertools
import time
import urllib.parse
from collections import deque
import config as _config
from yarl import URL
from extractors.base import ExtractorError, RateLimitError
from services.proxy_shared import seal_clearkey
import services.extractor_subtitles as extractor_subtitles


# Players retry the same URL in parallel while the registry hands out one
# shared extractor instance: one extraction, waiter requests join it.
_EXTRACT_INFLIGHT: dict[tuple, asyncio.Task] = {}

# A URL whose extraction keeps failing (e.g. a Turnstile page that launches
# Trawl and never solves) is not retried for a while, so a player loop
# cannot keep a browser process alive forever.
_EXTRACT_FAILS: dict[str, int] = {}
_EXTRACT_BACKOFF_UNTIL: dict[str, float] = {}
EXTRACT_FAIL_BACKOFF_SECONDS = 30.0
EXTRACT_FAIL_BACKOFF_MAX_SECONDS = 300.0
_EXTRACT_MAPS_MAX = 512

# Admin panel: what the extractor endpoint is doing right now and recently.
_EXTRACT_ACTIVITY: deque[dict] = deque(maxlen=50)
_EXTRACT_ACTIVE: dict[int, dict] = {}
_EXTRACT_ACTIVITY_SEQ = itertools.count(1)
_EXTRACT_HIDDEN_PARAMS = {"api_password", "drm_token", "clearkey", "token", "t", "key", "key_id", "stream_key"}


def _redact_extract_url(url: str) -> str:
    """Extractor URL without secrets, short enough for a table cell."""
    try:
        parts = urllib.parse.urlsplit(url or "")
    except Exception:
        return (url or "")[:160]
    pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    kept = [
        f"{key}={value[:80]}"
        for key, value in pairs
        if key not in _EXTRACT_HIDDEN_PARAMS
    ][:4]
    text = f"{parts.scheme}://{parts.netloc}{parts.path}"
    if kept:
        text += "?" + "&".join(kept)
    return text[:160]


def _activity_start(url, extractor, client, user_agent=""):
    rec = {
        "id": next(_EXTRACT_ACTIVITY_SEQ),
        "time": time.time(),
        "url": _redact_extract_url(url),
        "extractor": extractor or "auto",
        "client": client or "",
        "user_agent": (user_agent or "")[:512],
        "status": "running",
        "duration_ms": None,
        "error": "",
    }
    _EXTRACT_ACTIVITY.append(rec)
    _EXTRACT_ACTIVE[rec["id"]] = rec
    return rec


def _activity_finish(rec, status, error=""):
    if not rec:
        return
    _EXTRACT_ACTIVE.pop(rec["id"], None)
    rec["status"] = status
    rec["duration_ms"] = int((time.time() - rec["time"]) * 1000)
    rec["error"] = (error or "")[:160]


def _activity_backoff(url, extractor, client, user_agent=""):
    rec = {
        "id": next(_EXTRACT_ACTIVITY_SEQ),
        "time": time.time(),
        "url": _redact_extract_url(url),
        "extractor": extractor or "auto",
        "client": client or "",
        "user_agent": (user_agent or "")[:512],
        "status": "backoff",
        "duration_ms": 0,
        "error": "temporary backoff",
    }
    _EXTRACT_ACTIVITY.append(rec)


def extractor_activity():
    now = time.monotonic()
    recent = [dict(r) for r in list(_EXTRACT_ACTIVITY)[-20:]][::-1]
    return {
        "active": len(_EXTRACT_ACTIVE),
        "backoff": sum(1 for until in _EXTRACT_BACKOFF_UNTIL.values() if until > now),
        "recent": recent,
    }


def _trim(map_: dict) -> None:
    while len(map_) > _EXTRACT_MAPS_MAX:
        map_.pop(next(iter(map_)), None)


def _note_extract_failure(url: str, error: BaseException) -> None:
    # Requests joined to one extraction all receive the same exception object:
    # it is one failure, however many players were waiting.
    if getattr(error, "_extract_failure_noted", False):
        return
    error._extract_failure_noted = True
    now = time.monotonic()
    # Old failures do not count against a channel that breaks again much later.
    if now - _EXTRACT_BACKOFF_UNTIL.get(url, now) > EXTRACT_FAIL_BACKOFF_MAX_SECONDS:
        _EXTRACT_FAILS.pop(url, None)
    count = _EXTRACT_FAILS.get(url, 0) + 1
    _EXTRACT_FAILS[url] = count
    # 1st failure: no pause. Then 30s, 60s, 120s, 240s, 300s.
    wait = 0.0
    if count >= 2:
        wait = min(
            EXTRACT_FAIL_BACKOFF_MAX_SECONDS,
            EXTRACT_FAIL_BACKOFF_SECONDS * 2 ** min(count - 2, 4),
        )
    _EXTRACT_BACKOFF_UNTIL[url] = now + wait
    _trim(_EXTRACT_FAILS)
    _trim(_EXTRACT_BACKOFF_UNTIL)


def _note_extract_success(url: str) -> None:
    _EXTRACT_FAILS.pop(url, None)
    _EXTRACT_BACKOFF_UNTIL.pop(url, None)


def _extract_backoff_active(url: str) -> bool:
    blocked_until = _EXTRACT_BACKOFF_UNTIL.get(url)
    return bool(blocked_until and time.monotonic() < blocked_until)


def _is_internal_test_request(request) -> bool:
    """Admin extractor-test loopback probe: skip backoff/activity noise only."""
    if request.headers.get("X-EasyProxy-Test") != "1":
        return False
    remote = str(getattr(request, "remote", "") or "")
    return remote in {"127.0.0.1", "::1", "::ffff:127.0.0.1"}


def _instance_extract_lock(extractor) -> asyncio.Lock:
    lock = getattr(extractor, "_extract_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        extractor._extract_lock = lock
    return lock


def _extraction_key(extractor_key, url, kwargs, request) -> tuple:
    headers = getattr(request, "headers", None) or {}
    overrides = tuple(
        sorted(
            (str(k).lower(), str(v))
            for k, v in kwargs.items()
            if str(k).lower().startswith("h_")
        )
    )
    return (
        extractor_key or "",
        url,
        str(kwargs.get("proxy") or ""),
        bool(kwargs.get("bypass_warp")),
        str(kwargs.get("warp") or ""),
        str(kwargs.get("direct") or ""),
        str(headers.get("User-Agent", "")),
        str(headers.get("Cookie", "")),
        overrides,
    )


async def _coalesced_extract(key, factory):
    task = _EXTRACT_INFLIGHT.get(key)
    if task is None:
        task = asyncio.create_task(factory())
        _EXTRACT_INFLIGHT[key] = task

        def _cleanup(done, key=key):
            if _EXTRACT_INFLIGHT.get(key) is done:
                _EXTRACT_INFLIGHT.pop(key, None)

        task.add_done_callback(_cleanup)
    return await asyncio.shield(task)


def _protected_extractor_params(result: dict, expose_clearkey: bool = False) -> dict[str, str]:
    params = {
        str(key): str(value)
        for key, value in (result.get("query_params") or {}).items()
        if value is not None
    }
    clearkey = params.pop("clearkey", "")
    key_ids = params.pop("key_id", "")
    keys = params.pop("key", "")
    if not clearkey and key_ids and keys:
        kid_values = [value.strip() for value in key_ids.split(",")]
        key_values = [value.strip() for value in keys.split(",")]
        clearkey = ",".join(
            f"{kid}:{key}"
            for kid, key in zip(kid_values, key_values)
            if kid and key
        )
    if clearkey:
        params["drm_token"] = seal_clearkey(clearkey)
        if expose_clearkey:
            params["clearkey"] = clearkey
    return params


class HLSProxyExtractorHandlerMixin:

    async def handle_extractor_request(self, request):
        """
        Endpoint compatibile con MediaFlow-Proxy per ottenere informazioni sullo stream.
        Supporta redirect_stream per ridirezionare direttamente al proxy.
        """
        logger.debug(
            "📥 Extractor request: path=%s host=%s",
            request.path,
            request.query.get("host") or "auto",
        )

        if not check_password(request):
            req_url = request.query.get("url") or request.query.get("d", "?")
            logger.warning(f"⛔ Unauthorized extractor request [{req_url}]")
            return web.Response(status=401, text="Unauthorized: Invalid API Password")

        internal_test = _is_internal_test_request(request)
        bypass_warp = request.query.get("warp", "").lower() == "off"
        token = BYPASS_WARP_CONTEXT.set(bypass_warp)
        
        bypass_proxies = request.query.get("proxy", "").lower() == "off"
        proxy_bypass_token = BYPASS_PROXIES_CONTEXT.set(bypass_proxies)
        
        selected_proxy = None
        raw_proxy = request.query.get("proxy")
        if raw_proxy and raw_proxy.lower() != "off":
            selected_proxy = urllib.parse.unquote(raw_proxy)
            if "://" not in selected_proxy and "%3a" in selected_proxy.lower():
                selected_proxy = urllib.parse.unquote(selected_proxy)
            selected_proxy = _config.resolve_proxy_alias(selected_proxy)
        if selected_proxy and _config.is_warp_proxy_url(selected_proxy) and (
            bypass_warp or not _config._get_dynamic_warp_enabled()
        ):
            logger.debug(
                "Ignoring stale WARP proxy from extractor request: %s",
                selected_proxy,
            )
            selected_proxy = None
        proxy_token = SELECTED_PROXY_CONTEXT.set(selected_proxy)
        strict_proxy_token = STRICT_PROXY_CONTEXT.set(bool(selected_proxy))
        url = None
        extractor = None
        extractor_key = None
        failed = True
        activity = None
        cancelled = False
        error_text = ""

        try:
            # Supporta sia 'url' che 'd' come parametro
            url = request.query.get("url") or request.query.get("d")
            if not url:
                # Se non c'è URL, restituisci una pagina di aiuto JSON con gli host disponibili
                help_response = {
                    "message": "EasyProxy Extractor API",
                    "usage": {
                        "endpoint": "/extractor/video",
                        "host_endpoint": "/extractor/video.m3u8",
                        "mp4_host_endpoint": "/extractor/video.mp4",
                        "parameters": {
                            "d": "(Required) URL to extract. Supports plain text, URL encoded, or Base64.",
                            "url": "(Alias) Same as 'd'.",
                            "host": "(Optional) Force specific extractor (bypass auto-detect).",
                            "redirect_stream": "(Optional) 'true' to redirect to stream, 'false' for JSON.",
                            "expose_clearkey": "(Optional) 'true' to include raw ClearKey pairs in JSON responses.",
                            "api_password": "(Optional) API Password if configured.",
                        },
                    },
                    "available_hosts": [
                        "vavoo",
                        "vixsrc",
                        "vixcloud (vixsrc)",
                        "ads",
                        "sportsonline",
                        "tvizle",
                        "mixdrop",
                        "voe",
                        "streamtape",
                        "orion",
                        "freeshot",
                        "doodstream",
                        "dood (doodstream)",
                        "fastream",
                        "filelions",
                        "filemoon",
                        "lulustream",
                        "okru",
                        "streamwish",
                        "streamhg",
                        "supervideo",
                        "dlstreams",
                        "ntv (dlstreams)",
                        "dropload",
                        "uqload",
                        "vidmoly",
                        "vidlink",
                        "vidoza",
                        "turbovidplay",
                        "livetv",
                        "f16px",
                        "byse (f16px)",
                        "guardabest",
                        "mediaset",
                        "wittytv",
                        "raiplay",
                        "cinejoy",
                        "movy",
                        "fctv33",
                        "scorezone",
                        "matchora",
                        "htsport",
                        "timstreams",
                        "bintv (timstreams)",
                        "streamfree",
                        "ppv",
                        "sportontv (ppv)",
                        "reedstreams (ppv)",
                        "abyss",
                        "partite",
                        "ondemand",
                        "embdlol",
                        "realembeds (embdlol)",
                        "pitsport (embdlol)",
                        "guidetv (embdlol)",
                        "live24 (embdlol)",
                        "aurasports",
                        "gurux (aurasports)",
                        "streamultras",
                        "futbolx",
                        "tvnow",
                        "iptvorg",
                        "tvatlas (iptvorg)",
                        "globalfreetv (iptvorg)",
                        "mega",
                    ],
                    "examples": [
                        f"{get_public_base_url(request)}/extractor/video?d=https://vavoo.to/channel/123",
                        f"{get_public_base_url(request)}/extractor/video?d=https://kool.to/kool-iptv/play/abc123",
                        f"{get_public_base_url(request)}/extractor/video.m3u8?host=vavoo&d=https://custom-link.com",
                        f"{get_public_base_url(request)}/extractor/video.mp4?host=mixdrop&d=https://mixdrop.co/e/ABC123XYZ",
                        f"{get_public_base_url(request)}/extractor/video?host=fctv33&d=https://fctv33.stream/match/123/stream/456",
                        f"{get_public_base_url(request)}/extractor/video.m3u8?host=scorezone&d=https://scorezonetv.live/iptv/CHANNEL_ID",
                        f"{get_public_base_url(request)}/extractor/video.m3u8?host=htsport&d=https://htsport.me/calciohd.htm",
                        f"{get_public_base_url(request)}/extractor/video.m3u8?host=matchora&d=https://matchora.pro/embed/channel/692391",
                        f"{get_public_base_url(request)}/extractor/video?host=tvizle&d=https://tvizle.tr/izle/trt-1",
                        f"{get_public_base_url(request)}/extractor/video.m3u8?host=timstreams&d=https://tim-streams.com/channel/abc",
                        f"{get_public_base_url(request)}/extractor/video.m3u8?host=bintv&d=https://bintv.app/watch/CHANNEL_SLUG",
                        f"{get_public_base_url(request)}/extractor/video?host=streamfree&d=https://streamfree.top/player/football/new-england-patriots-vs-detroit-lions",
                        f"{get_public_base_url(request)}/extractor/video?host=ppv&d=https://ppv.st/live/nfl-network",
                        f"{get_public_base_url(request)}/extractor/video.m3u8?host=sportontv&d=https://sportontv.stream/new3/player.html?id=SHARE_ID",
                        f"{get_public_base_url(request)}/extractor/video.m3u8?host=reedstreams&d=https://reedstreams.pk/watch/EVENT_ID",
                        f"{get_public_base_url(request)}/extractor/video.m3u8?host=gurux&d=https://gurux.sportsguru.st/watch/EVENT_ID",
                        f"{get_public_base_url(request)}/extractor/video.m3u8?host=movy&d=https://www.movy.sx/movie/27205",
                        f"{get_public_base_url(request)}/extractor/video.mp4?host=abyss&d=https://abysscdn.com/?v=VIDEO_ID",
                        f"{get_public_base_url(request)}/extractor/video.m3u8?host=partite&d=https://www.partite-diretta.cc/film/tt1375666",
                        f"{get_public_base_url(request)}/extractor/video.m3u8?host=ondemand&d=https://ondemand.st/channel/dazn-zona-italy",
                        f"{get_public_base_url(request)}/extractor/video.m3u8?host=embdlol&d=https://embdlol.st/embed/VIDEO_ID",
                        f"{get_public_base_url(request)}/extractor/video.m3u8?host=aurasports&d=https://aurasports.live/event/espn-401879190",
                        f"{get_public_base_url(request)}/extractor/video.m3u8?host=streamultras&d=https://streamultrashq.com/live-tv/espnews-720p/",
                        f"{get_public_base_url(request)}/extractor/video.m3u8?host=futbolx&d=https://www.futbol-x.xyz/live/EVENT_URI_NAME",
                        f"{get_public_base_url(request)}/extractor/video.m3u8?host=tvnow&d=https://tvnow.st/watch/abc",
                        f"{get_public_base_url(request)}/extractor/video.m3u8?host=iptvorg&d=https://tvatlas.app/channel/BloombergTV.us",
                        f"{get_public_base_url(request)}/extractor/video?host=mega&d=https://mega.nz/file/FILE_HANDLE#KEY",
                        f"{get_public_base_url(request)}/extractor/video?d=BASE64_STRING",
                    ],
                }
                return web.json_response(help_response)

            # Decodifica URL se necessario
            try:
                url = urllib.parse.unquote(url)
            except:
                pass

            # 2. Base64 Decoding (Try)
            try:
                # Tentativo di decodifica Base64 se non sembra un URL valido o se richiesto
                # Aggiunge padding se necessario
                padded_url = url + "=" * (-len(url) % 4)
                decoded_bytes = base64.b64decode(padded_url, validate=True)
                decoded_str = decoded_bytes.decode("utf-8").strip()

                # Verifica se il risultato sembra un URL valido
                if decoded_str.startswith("http://") or decoded_str.startswith(
                    "https://"
                ):
                    url = decoded_str
                    logger.debug(f"🔓 Base64 decoded URL: {url}")
            except Exception:
                # Non è Base64 o non è un URL valido, proseguiamo con l'originale
                pass

            host_param = request.query.get("host")
            if not internal_test and _extract_backoff_active(url):
                wait = _EXTRACT_BACKOFF_UNTIL[url] - time.monotonic()
                logger.warning("⏸️ Extractor backoff (%.0fs left) [%s]", wait, url)
                _activity_backoff(
                    url,
                    host_param,
                    _config.get_client_ip(request),
                    request.headers.get("User-Agent", ""),
                )
                return web.Response(
                    status=503,
                    text="Extractor temporarily unavailable (backoff)",
                )
            activity = None if internal_test else _activity_start(
                url,
                host_param or "auto",
                _config.get_client_ip(request),
                request.headers.get("User-Agent", ""),
            )
            redirect_stream = (
                request.query.get("redirect_stream", "false").lower() == "true"
            )
            logger.info(
                f"🔍 Extracting: {url} (Host: {host_param}, Redirect: {redirect_stream})"
            )

            # Collect all query parameters to pass to the extractor
            extractor_kwargs = dict(request.query)
            extractor_kwargs.pop('url', None) # Remove to avoid duplicate argument error
            extractor_kwargs.pop('d', None)   # Remove to avoid duplicate argument error
            if selected_proxy:
                extractor_kwargs['proxy'] = selected_proxy
            extractor_kwargs['request_headers'] = dict(request.headers)

            logger.debug(f"Extractor Debug: Initial bypass_warp from query: {bypass_warp}")

            extractor = await self.get_extractor(
                url, dict(request.headers), host=host_param, bypass_warp=bypass_warp
            )
            try:
                # Check if this extractor should bypass WARP or proxies based on admin config
                extractor_key = self._extractor_key_for_instance(extractor)
                if extractor_key:
                    base_key = extractor_key.replace("_direct", "").replace("_noproxy", "")

                    # Check WARP-off extractor policy.
                    warp_off_list = config_store.get("warp_off_extractors", [])
                    if base_key in warp_off_list:
                        bypass_warp = True
                        BYPASS_WARP_CONTEXT.set(True)
                        logger.debug(f"WARP off for extractor: {base_key}")

                    # Check proxy off
                    proxy_off_list = config_store.get("proxy_off_extractors", [])
                    if base_key in proxy_off_list:
                        BYPASS_PROXIES_CONTEXT.set(True)
                        logger.debug(f"Proxy off for extractor: {base_key}")

                    if base_key in warp_off_list or base_key in proxy_off_list:
                        self._retire_extractors([extractor])
                        extractor = await self.get_extractor(
                            url, dict(request.headers), host=host_param, bypass_warp=bypass_warp
                        )

                extractor_timeout = getattr(extractor, "REQUEST_TIMEOUT_TOTAL", 30)

                async def _run_extraction():
                    # Different URLs can still share one extractor instance:
                    # serialize them, the instance keeps per-call state.
                    async with _instance_extract_lock(extractor):
                        async with self.hold_extractor(extractor):
                            return await asyncio.wait_for(
                                extractor.extract(url, **extractor_kwargs),
                                timeout=extractor_timeout,
                            )

                result = await _coalesced_extract(
                    _extraction_key(extractor_key, url, extractor_kwargs, request),
                    _run_extraction,
                )
                failed = False
            finally:
                if not failed:
                    self._retire_extractors([extractor])
            result_query_params = _protected_extractor_params(
                result,
                expose_clearkey=(
                    not redirect_stream
                    and request.query.get("expose_clearkey", "").lower() == "true"
                ),
            )
            extractor_key = getattr(extractor, "extractor_name", None) or self._extractor_key_for_instance(extractor)
            if extractor_key:
                extractor_key = extractor_key.replace("_direct", "").replace("_noproxy", "")
            if activity:
                activity["extractor"] = extractor_key or activity["extractor"]
            stream_key = request.query.get("stream_key")
            if not stream_key:
                source_key = self._stream_key_for_url(
                    request.query.get("orig_url") or url
                ) or "stream"
                stream_key = self._reuse_stream_key(
                    source_key, _config.get_client_ip(request)
                )

            stream_url = result["destination_url"]
            stream_headers = result.get("request_headers", {})
            mediaflow_endpoint = result.get("mediaflow_endpoint", "hls_proxy")
            force_disable_ssl = result.get("disable_ssl", False)
            selected_proxy = result.get("selected_proxy") or selected_proxy
            if not selected_proxy and extractor:
                selected_proxy = (
                    getattr(extractor, "last_used_proxy", None)
                    or getattr(extractor, "selected_proxy", None)
                    or getattr(extractor, "_session_proxy", None)
                    or getattr(extractor, "session_proxy", None)
                )
                # ✅ FIX: Se bypass_warp è True e il proxy selezionato è WARP,
                # ignoralo per evitare che un _session_proxy stantio su un estrattore
                # cache-forzato (es. GenericHLSExtractor) prevalga su warp=off.
                if bypass_warp and _shared.WARP_PROXY_URL and selected_proxy == _shared.WARP_PROXY_URL:
                    logger.debug(
                        "Extractor: ignoring stale WARP _session_proxy from extractor because bypass_warp=True"
                    )
                    selected_proxy = None

            if selected_proxy and _config.is_warp_proxy_url(selected_proxy) and (
                bypass_warp or not _config._get_dynamic_warp_enabled()
            ):
                logger.debug(
                    "Ignoring stale WARP route after extractor selection: %s",
                    selected_proxy,
                )
                selected_proxy = None

            # ✅ FIX: Resetta SELECTED_PROXY_CONTEXT al valore effettivo.
            # get_preferred_proxy_for_url (chiamato dall'estrattore in _get_session)
            # setta questo context a un proxy, ma dopo aver deciso selected_proxy
            # vogliamo che le chiamate successive PARTANO DA QUESTO STATO.
            SELECTED_PROXY_CONTEXT.set(selected_proxy)

            force_direct = result.get("force_direct", False)
            bypass_warp = result.get("bypass_warp", bypass_warp)

            # The extractor may return its own routing fields (VidFast's
            # runner does not know about the admin toggle). Never let that
            # result clear an admin-enforced bypass before building the relay.
            admin_warp_off, admin_proxy_off = get_extractor_routing_overrides(extractor_key)
            if admin_warp_off:
                bypass_warp = True
                BYPASS_WARP_CONTEXT.set(True)
                if selected_proxy and _config.is_warp_proxy_url(selected_proxy):
                    selected_proxy = None
            if admin_proxy_off:
                BYPASS_PROXIES_CONTEXT.set(True)

            # The extractor can return a route after the first validation. Apply
            # the effective WARP policy one final time before generating URLs.
            if selected_proxy and _config.is_warp_proxy_url(selected_proxy) and (
                bypass_warp or not _config._get_dynamic_warp_enabled()
            ):
                logger.debug(
                    "Ignoring stale WARP route before redirect: %s",
                    selected_proxy,
                )
                selected_proxy = None
            SELECTED_PROXY_CONTEXT.set(selected_proxy)

            if result.get("subtitles"):
                extractor_subtitles.remember(
                    stream_key,
                    result.get("subtitles"),
                    stream_headers,
                    bypass_warp,
                    BYPASS_PROXIES_CONTEXT.get() or bypass_proxies,
                    selected_proxy,
                    extractor_key or "",
                )

            logger.debug(f"Extractor Debug: Extractor result selected_proxy: {selected_proxy}")

            # Log dello stato dell'estrattore
            logger.debug(f"Extractor Debug: Extractor result bypass_warp: {result.get('bypass_warp')}")

            # Non forziamo più l'override qui, lasciamo che sia la scelta iniziale a comandare
            # bypass_warp = bypass_warp (rimane quello definito all'inizio a riga 1902)

            logger.debug(f"Extractor Debug: Final bypass_warp for redirect: {bypass_warp}")

            logger.info(
                f"✅ Extraction success: {stream_url[:50]}... Endpoint: {mediaflow_endpoint}"
            )

            # Costruisci l'URL del proxy per questo stream
            proxy_base = get_public_base_url(request)

            # Determina l'endpoint corretto
            endpoint = "/proxy/hls/manifest.m3u8"

            # Check extension of the actual path, not the whole URL
            path_lower = urllib.parse.urlparse(stream_url).path.lower()
            is_direct_video = any(path_lower.endswith(ext) for ext in [".mp4", ".mkv", ".avi", ".mov", ".flv", ".wmv"])

            if mediaflow_endpoint == "mega_proxy":
                endpoint = "/proxy/mega"
            elif path_lower.endswith(".m3u8"):
                endpoint = "/proxy/hls/manifest.m3u8"
            elif mediaflow_endpoint == "proxy_stream_endpoint" or is_direct_video:
                endpoint = "/proxy/stream"
            elif (
                mediaflow_endpoint == "mpd_manifest_proxy"
                or ".mpd" in path_lower
                or "manifest" in path_lower and "dash" in path_lower
            ):
                endpoint = "/proxy/mpd/manifest.m3u8"

            encoded_url = urllib.parse.quote(stream_url, safe="")
            forced_max_res = self._request_forces_max_res(
                request,
                extractor_key,
                "mpd" if endpoint.endswith("/manifest.mpd") else "hls",
            )
            header_params = "".join(
                [
                    f"&h_{urllib.parse.quote(key)}={urllib.parse.quote(value)}"
                    for key, value in stream_headers.items()
                ]
            )

            # Aggiungi api_password se presente
            api_password = request.query.get("api_password")
            if api_password:
                header_params += f"&api_password={api_password}"

            if force_disable_ssl:
                header_params += "&disable_ssl=1"

            if bypass_warp:
                header_params += "&warp=off"
            if BYPASS_PROXIES_CONTEXT.get():
                header_params += "&proxy=off"
            elif selected_proxy:
                header_params += f"&proxy={urllib.parse.quote(selected_proxy)}"
            if force_direct:
                header_params += "&direct=1"
            orig_url_val = request.query.get("orig_url") or url
            if orig_url_val:
                header_params += f"&orig_url={urllib.parse.quote(orig_url_val, safe='')}"
            if extractor_key:
                header_params += f"&extractor_key={urllib.parse.quote(extractor_key, safe='')}"
            if stream_key:
                header_params += f"&stream_key={urllib.parse.quote(stream_key, safe='')}"
            if forced_max_res:
                header_params += "&max_res=true"
            for key, value in result_query_params.items():
                header_params += (
                    f"&{urllib.parse.quote(key, safe='')}="
                    f"{urllib.parse.quote(value, safe='')}"
                )

            # 1. URL COMPLETO (Solo per il redirect)
            full_proxy_url = f"{proxy_base}{endpoint}?d={encoded_url}{header_params}"

            # Carry over redirect_stream param for nested redirects
            if redirect_stream:
                full_proxy_url += "&redirect_stream=true"

            # Always send HLS playback to the stable proxy manifest instead of
            # serving the playlist from this endpoint. This keeps reloads off
            # the extractor (and avoids re-resolving signed provider URLs).
            if redirect_stream and endpoint == "/proxy/hls/manifest.m3u8":
                logger.info(
                    "[PLAY] Redirecting %s manifest to the stable proxy URL",
                    extractor_key or "HLS",
                )
                return web.HTTPFound(full_proxy_url)

            if redirect_stream and endpoint == "/proxy/mega":
                logger.info("[PLAY] Redirecting MEGA stream to the stable proxy URL")
                return web.HTTPFound(full_proxy_url)

            if redirect_stream and endpoint == "/proxy/mpd/manifest.m3u8":
                proxy_query = {
                    "d": stream_url,
                    **{
                        f"h_{key}": value
                        for key, value in stream_headers.items()
                    },
                    **result_query_params,
                }
                if api_password:
                    proxy_query["api_password"] = api_password
                if force_disable_ssl:
                    proxy_query["disable_ssl"] = "1"
                if bypass_warp:
                    proxy_query["warp"] = "off"
                if BYPASS_PROXIES_CONTEXT.get():
                    proxy_query["proxy"] = "off"
                elif selected_proxy:
                    proxy_query["proxy"] = selected_proxy
                if force_direct:
                    proxy_query["direct"] = "1"
                if extractor_key:
                    proxy_query["extractor_key"] = extractor_key
                if stream_key:
                    proxy_query["stream_key"] = stream_key
                if forced_max_res:
                    proxy_query["max_res"] = "true"
                proxy_request = request.clone(
                    rel_url=URL(endpoint).with_query(proxy_query)
                )
                return await self.handle_proxy_request(proxy_request)

            if redirect_stream:
                logger.info("[PLAY] Proxying stream directly without redirect")
                return await self._proxy_stream(
                    request,
                    stream_url,
                    stream_headers,
                    bypass_warp=bypass_warp,
                    forced_proxy=selected_proxy,
                    force_direct=force_direct,
                    extractor_key=extractor_key,
                    stream_key=stream_key,
                )

            # 2. URL PULITO (Per il JSON stile MediaFlow)
            q_params = {}
            q_params.update(result_query_params)
            if api_password:
                q_params["api_password"] = api_password
            if selected_proxy:
                q_params["proxy"] = selected_proxy
            if bypass_warp:
                q_params["warp"] = "off"
            if BYPASS_PROXIES_CONTEXT.get():
                q_params["proxy"] = "off"
            if extractor_key:
                q_params["extractor_key"] = extractor_key
            if stream_key:
                q_params["stream_key"] = stream_key

            response_data = {
                "destination_url": stream_url,
                "request_headers": stream_headers,
                "mediaflow_endpoint": mediaflow_endpoint,
                "mediaflow_proxy_url": f"{proxy_base}{endpoint}",
                "query_params": q_params,
            }

            logger.info(
                "✅ Extractor OK: %s [%s]",
                request_log_context(
                    request,
                    stream_url,
                    route=safe_log_route(selected_proxy),
                    extractor=extractor,
                ),
                stream_url[:50],
            )
            if not internal_test:
                _note_extract_success(url)
            return web.json_response(response_data)

        except Exception as e:
            error_message = str(e).lower()
            # Per errori attesi (video non trovato, servizio non disponibile), non stampare il traceback
            is_expected_error = any(
                x in error_message
                for x in [
                    "not found",
                    "unavailable",
                    "403",
                    "forbidden",
                    "502",
                    "bad gateway",
                    "timeout",
                    "temporarily unavailable",
                    "removed",
                    "deleted",
                    "expired",
                    "no longer available",
                ]
            ) or isinstance(e, (asyncio.TimeoutError, asyncio.CancelledError, ExtractorError))  # ponytail: expected extractor failures shouldn't print a traceback

            error_desc = str(e) or type(e).__name__
            error_text = error_desc
            log_proxy = selected_proxy or (
                getattr(extractor, "last_used_proxy", None)
                or getattr(extractor, "selected_proxy", None)
                or getattr(extractor, "_session_proxy", None)
                or getattr(extractor, "session_proxy", None)
            )
            error_context = request_log_context(
                request,
                url,
                route=safe_log_route(log_proxy),
                extractor=extractor,
            )
            if isinstance(e, asyncio.CancelledError):
                # Client disconnected: another waiter may still use the extractor.
                failed = False
                cancelled = True
                logger.info("Extractor request cancelled (client disconnected) [%s]", error_context)
                raise
            failed = True
            if url and not internal_test:
                _note_extract_failure(url, e)
            if isinstance(e, RateLimitError):
                logger.warning(
                    "⏳ Extractor rate limited: %s [%s]",
                    error_desc,
                    error_context,
                )
            elif is_expected_error:
                logger.error(
                    "❌ Extractor request failed: %s [%s]",
                    error_desc,
                    error_context,
                )
            else:
                logger.error(
                    "❌ Error in extractor request: %s [%s]",
                    error_desc,
                    error_context,
                )
                import traceback
                traceback.print_exc()

            status_code = 500
            response_headers = {}
            if isinstance(e, RateLimitError):
                # Tell the caller to back off instead of retrying immediately.
                status_code = 429
                response_headers["Retry-After"] = str(
                    max(1, int(getattr(e, "retry_after", 0) or 0))
                )
            elif isinstance(e, ExtractorError) or "not found" in error_message or "pick failed" in error_message:
                status_code = 404

            return web.json_response(
                {"error": error_desc, "status": "error"},
                status=status_code,
                headers=response_headers,
            )
        finally:
            BYPASS_WARP_CONTEXT.reset(token)
            BYPASS_PROXIES_CONTEXT.reset(proxy_bypass_token)
            SELECTED_PROXY_CONTEXT.reset(proxy_token)
            STRICT_PROXY_CONTEXT.reset(strict_proxy_token)
            # Registry instances are shared. Their owner closes them at shutdown,
            # not when one of several concurrent requests finishes. A failed
            # extraction is the exception: releasing its sockets right away is
            # what stops the "Unclosed client session" leaks.
            if failed:
                await self._close_extractor_now(extractor)
            else:
                self._retire_extractors([extractor])
            if not internal_test:
                _activity_finish(
                    activity,
                    "cancelled" if cancelled else ("error" if failed else "ok"),
                    error_text,
                )
