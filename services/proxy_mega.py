import asyncio
import os
import time
import urllib.parse

import aiohttp
from aiohttp import ClientPayloadError

import config as _config
from extractors.base import ExtractorError
from extractors.mega import (
    MEGA_API,
    MegaApiError,
    RangeNotSatisfiable,
    decrypt_mega_attributes,
    derive_mega_aes,
    mega_api_request_body,
    mega_api_url,
    mega_ctr_cipher,
    mega_ctr_decrypt,
    parse_mega_api_response,
    parse_mega_link_details,
    parse_range_header,
)
from services.proxy_shared import (
    BYPASS_PROXIES_CONTEXT,
    BYPASS_WARP_CONTEXT,
    SELECTED_PROXY_CONTEXT,
    STRICT_PROXY_CONTEXT,
    check_password,
    get_client_ip,
    get_extractor_routing_overrides,
    logger,
    request_log_context,
    safe_log_route,
    web,
)

_MEGA_G_TTL = 600.0
_MEGA_G_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}
_MEGA_CONTENT_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".avi": "video/x-msvideo",
    ".mov": "video/quicktime",
    ".ts": "video/mp2t",
    ".flv": "video/x-flv",
    ".wmv": "video/x-ms-wmv",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
}


def _mega_content_type(attrs: dict | None) -> str:
    name = str((attrs or {}).get("n") or "").lower()
    return _MEGA_CONTENT_TYPES.get(os.path.splitext(name)[1], "video/x-matroska")


def _mega_error_response(status: int, message: str) -> web.Response:
    return web.Response(
        status=status,
        text=message,
        headers={
            "Content-Type": "text/plain; charset=utf-8",
            "Access-Control-Allow-Origin": "*",
        },
    )


class HLSProxyMegaMixin:

    async def _mega_api_fetch(
        self, session, handle: str, folder_id: str | None = None
    ) -> dict:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            async with session.post(
                mega_api_url(handle, folder_id=folder_id),
                json=mega_api_request_body(handle, folder_id=folder_id),
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status == 509 or resp.status == 429:
                    raise MegaApiError("MEGA transfer quota exceeded", 429)
                if resp.status != 200:
                    status_code = 503 if resp.status >= 500 else 502
                    raise MegaApiError(f"MEGA API returned HTTP {resp.status}", status_code)
                try:
                    payload = await resp.json(content_type=None)
                except Exception:
                    raise MegaApiError("MEGA API returned an invalid response", 502)
        except MegaApiError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError):
            raise MegaApiError("MEGA API unavailable", 503)
        return parse_mega_api_response(payload)

    async def _mega_resolve_file(
        self, session, handle: str, force_refresh: bool = False,
        folder_id: str | None = None,
    ) -> dict:
        now = time.monotonic()
        cache_key = (handle, folder_id or "")
        cached = _MEGA_G_CACHE.get(cache_key)
        if cached and not force_refresh and cached[0] > now:
            return cached[1]
        info = await self._mega_api_fetch(session, handle, folder_id=folder_id)
        entry = {
            "g": str(info.get("g") or ""),
            "s": int(info.get("s") or 0),
            "at": info.get("at") or "",
        }
        _MEGA_G_CACHE[cache_key] = (now + _MEGA_G_TTL, entry)
        if len(_MEGA_G_CACHE) > 128:
            for key, (expires, _) in list(_MEGA_G_CACHE.items()):
                if expires <= now:
                    _MEGA_G_CACHE.pop(key, None)
        return entry

    async def _stream_mega_decrypted(
        self, request, resp, aes_key, counter_base, start,
        status, response_headers, content_length,
    ):
        cipher = mega_ctr_cipher(aes_key, counter_base, start)
        response = web.StreamResponse(status=status, headers=response_headers)
        await response.prepare(request)
        remaining = content_length
        client_gone = False
        try:
            async for chunk in resp.content.iter_any():
                if self._client_gone(request):
                    client_gone = True
                    break
                plain = cipher.decrypt(chunk)
                if remaining is not None:
                    if len(plain) > remaining:
                        plain = plain[:remaining]
                    remaining -= len(plain)
                if plain:
                    await self._write_with_backpressure(response, plain)
                if remaining is not None and remaining <= 0:
                    break
            if not client_gone:
                await response.write_eof()
            return response
        except asyncio.CancelledError:
            client_gone = True
            raise
        except (ClientPayloadError, ConnectionResetError, OSError) as exc:
            client_gone = True
            logger.debug("MEGA stream interrupted: %s", exc)
            return response
        finally:
            if client_gone:
                try:
                    resp.close()
                except Exception:
                    pass

    async def handle_mega_stream(self, request):
        """Decrypted progressive MEGA stream proxy with Range support."""
        if not check_password(request):
            logger.warning(
                "⛔ Access denied: Invalid or missing API Password. IP: %s",
                get_client_ip(request),
            )
            return web.Response(status=401, text="Unauthorized: Invalid API Password")
        if request.method not in ("GET", "HEAD"):
            return web.Response(
                status=405,
                text="Method Not Allowed",
                headers={"Allow": "GET, HEAD"},
            )
        mega_link = request.query.get("d") or request.query.get("url")
        if not mega_link:
            return _mega_error_response(400, "Missing 'd' parameter")
        try:
            details = parse_mega_link_details(mega_link)
            handle = details["handle"]
            key_b64 = details["key_b64"]
            folder_id = details["folder_id"]
            aes_key, counter_base = derive_mega_aes(key_b64)
        except ExtractorError as exc:
            return _mega_error_response(400, str(exc))

        bypass_warp = request.query.get("warp", "").lower() == "off"
        bypass_proxies = request.query.get("proxy", "").lower() == "off"
        extractor_key = request.query.get("extractor_key")
        admin_warp_off, admin_proxy_off = get_extractor_routing_overrides(extractor_key)
        if admin_warp_off:
            bypass_warp = True
        if admin_proxy_off:
            bypass_proxies = True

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
                "Ignoring stale WARP proxy from relay URL: %s",
                selected_proxy,
            )
            selected_proxy = None
        force_direct = self._should_force_direct_from_query(request)

        warp_token = BYPASS_WARP_CONTEXT.set(bypass_warp)
        proxy_token = BYPASS_PROXIES_CONTEXT.set(bypass_proxies)
        selected_token = SELECTED_PROXY_CONTEXT.set(selected_proxy)
        strict_token = STRICT_PROXY_CONTEXT.set(bool(selected_proxy))
        stream_key = request.query.get("stream_key")
        try:
            api_session, api_proxy = await self._get_proxy_session(
                MEGA_API,
                bypass_warp=bypass_warp,
                forced_proxy=selected_proxy,
                session_key=stream_key,
                force_direct=force_direct,
            )
            info = await self._mega_resolve_file(
                api_session, handle, folder_id=folder_id
            )
            size = max(0, int(info.get("s") or 0))
            attrs = decrypt_mega_attributes(info.get("at"), aes_key)
            content_type = _mega_content_type(attrs)
            try:
                parsed_range = parse_range_header(request.headers.get("Range"), size)
            except RangeNotSatisfiable:
                return web.Response(
                    status=416,
                    text="Range Not Satisfiable",
                    headers={
                        "Content-Range": f"bytes */{size}",
                        "Accept-Ranges": "bytes",
                        "Access-Control-Allow-Origin": "*",
                    },
                )
            if parsed_range is not None:
                start, end = parsed_range
                status = 206
                content_length = end - start + 1
            else:
                start, end = 0, max(size - 1, 0)
                status = 200
                content_length = size

            response_headers = {
                "Content-Type": content_type,
                "Accept-Ranges": "bytes",
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                "Access-Control-Allow-Headers": "Range, Content-Type",
                "Cache-Control": "no-transform",
                "Content-Encoding": "identity",
                "Content-Length": str(content_length),
            }
            if parsed_range is not None:
                response_headers["Content-Range"] = f"bytes {start}-{end}/{size}"

            if request.method == "HEAD":
                return web.Response(status=status, headers=response_headers)

            upstream_headers = {"Accept-Encoding": "identity"}
            user_agent = request.headers.get("User-Agent")
            if user_agent:
                upstream_headers["User-Agent"] = user_agent
            attempts = 0
            while True:
                g_url = info.get("g") or ""
                if not g_url:
                    return _mega_error_response(404, "MEGA file unavailable")
                up_session, up_proxy = await self._get_proxy_session(
                    g_url,
                    bypass_warp=bypass_warp,
                    forced_proxy=selected_proxy,
                    session_key=stream_key,
                    force_direct=force_direct,
                )
                req_headers = dict(upstream_headers)
                if parsed_range is not None:
                    req_headers["Range"] = f"bytes={start}-{end}"
                refresh_g = False
                try:
                    async with up_session.get(g_url, headers=req_headers) as resp:
                        if resp.status in (403, 410):
                            if attempts == 0:
                                attempts += 1
                                refresh_g = True
                            else:
                                return _mega_error_response(404, "MEGA file unavailable")
                        elif resp.status == 509 or resp.status == 429:
                            return _mega_error_response(429, "MEGA transfer quota exceeded")
                        elif resp.status == 404:
                            return _mega_error_response(404, "MEGA file unavailable")
                        elif resp.status not in (200, 206):
                            code = 503 if resp.status >= 500 else 502
                            return _mega_error_response(code, f"MEGA upstream error (HTTP {resp.status})")
                        elif parsed_range is not None and resp.status == 200 and start > 0:
                            return _mega_error_response(502, "MEGA upstream ignored Range")
                        else:
                            logger.info(
                                "📡 [MEGA] Streaming %s via %s [%s]",
                                handle,
                                safe_log_route(up_proxy or api_proxy),
                                request_log_context(
                                    request,
                                    g_url,
                                    route=safe_log_route(up_proxy or api_proxy),
                                    extractor="mega",
                                ),
                            )
                            return await self._stream_mega_decrypted(
                                request,
                                resp,
                                aes_key,
                                counter_base,
                                start,
                                status,
                                response_headers,
                                content_length,
                            )
                except aiohttp.ClientError as exc:
                    return _mega_error_response(503, f"MEGA upstream connection failed: {exc}")
                if refresh_g:
                    info = await self._mega_resolve_file(
                        api_session, handle, force_refresh=True,
                        folder_id=folder_id,
                    )
                    continue
        except MegaApiError as exc:
            return _mega_error_response(exc.status_code, str(exc))
        except ExtractorError as exc:
            return _mega_error_response(400, str(exc))
        except aiohttp.ClientError as exc:
            return _mega_error_response(503, f"MEGA upstream connection failed: {exc}")
        except Exception as exc:
            logger.error("❌ MEGA proxy error for %s: %s", handle, exc, exc_info=True)
            return _mega_error_response(502, "MEGA proxy error")
        finally:
            BYPASS_WARP_CONTEXT.reset(warp_token)
            BYPASS_PROXIES_CONTEXT.reset(proxy_token)
            SELECTED_PROXY_CONTEXT.reset(selected_token)
            STRICT_PROXY_CONTEXT.reset(strict_token)
