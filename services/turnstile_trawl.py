"""Trawl-backed Turnstile solver for DLStreams and Sportsonline player gates."""

from __future__ import annotations

import json
import logging
from urllib.parse import parse_qs, urlsplit

from services.trawl import TrawlScrapeSolution, scrape_page

logger = logging.getLogger(__name__)


async def _captures(
    page_url: str,
    proxy: str | None,
    allow_direct: bool,
    timeout: float,
    parent_url: str | None,
    attempts: int,
    path: str | tuple[str, ...],
    exclude: str = "",
) -> tuple[TrawlScrapeSolution, list[dict]] | None:
    target = parent_url or page_url
    attempts = max(1, int(attempts))
    timeout = max(1.0, float(timeout))
    paths = (path,) if isinstance(path, str) else tuple(path)
    for attempt in range(1, attempts + 1):
        try:
            result = await scrape_page(
                target,
                proxy_url=proxy,
                allow_direct=allow_direct,
                capture_responses=paths,
                max_timeout_ms=max(30000, int(timeout * 1000)),
                settle_timeout_ms=min(15000, max(1000, int(timeout * 1000) - 5000)),
            )
        except Exception as e:
            logger.debug(
                "Trawl Turnstile: attempt %d/%d failed for %s: %r",
                attempt,
                attempts,
                target,
                e,
            )
            continue
        entries = [
            entry
            for entry in reversed(result.captured_responses)
            if any(pattern in str(entry.get("url") or "") for pattern in paths)
            and (not exclude or exclude not in str(entry.get("url") or ""))
        ]
        if entries:
            return result, entries
        logger.info(
            "Trawl Turnstile: attempt %d/%d did not capture %s for %s",
            attempt,
            attempts,
            path,
            target,
        )
    return None


async def solve_premium_ticket(
    page_url: str,
    proxy: str | None = None,
    timeout: float = 45.0,
    parent_url: str | None = None,
    attempts: int = 2,
    allow_direct: bool = False,
) -> dict | None:
    """Capture the premium playlist ticket from the parent page load."""
    found = await _captures(
        page_url,
        proxy,
        allow_direct,
        timeout,
        parent_url,
        attempts,
        "/api/playlist-token",
    )
    if not found:
        return None
    result, entries = found
    for entry in entries:
        try:
            query = parse_qs(urlsplit(str(entry.get("url") or "")).query)
            ticket = (query.get("tk") or [""])[0]
            if not ticket:
                continue
            body = entry.get("body")
            data = json.loads(body) if isinstance(body, str) else body
            if not isinstance(data, dict):
                data = {}
            return {
                "success": True,
                "ticket": ticket,
                "token": data.get("token") or None,
                "k": data.get("k"),
                "ttl": data.get("ttl"),
                "_solver_user_agent": result.user_agent or "",
            }
        except (ValueError, TypeError) as e:
            logger.debug("Trawl Turnstile: invalid playlist-token capture: %r", e)
    logger.info(
        "Trawl Turnstile: captured response without a premium ticket for %s", page_url
    )
    return None


async def solve_player_stream(
    page_url: str,
    proxy: str | None = None,
    timeout: float = 45.0,
    parent_url: str | None = None,
    attempts: int = 2,
    allow_direct: bool = False,
) -> dict | None:
    """Capture the player stream solution returned by the /turnstile/ endpoint."""
    found = await _captures(
        page_url,
        proxy,
        allow_direct,
        timeout,
        parent_url,
        attempts,
        ("/turnstile/", ".m3u8"),
        exclude="challenges.cloudflare.com",
    )
    if not found:
        return None
    result, entries = found
    first_m3u8 = next(
        (
            str(entry.get("url") or "")
            for entry in reversed(entries)
            if ".m3u8" in str(entry.get("url") or "")
        ),
        None,
    )
    for entry in entries:
        entry_url = str(entry.get("url") or "")
        if "/turnstile/" not in entry_url:
            continue
        try:
            body = entry.get("body")
            data = json.loads(body) if isinstance(body, str) else body
        except (ValueError, TypeError) as e:
            logger.debug("Trawl Turnstile: invalid stream capture: %r", e)
            continue
        if not isinstance(data, dict):
            continue
        stream_url = data.get("stream_url_nop2p") or data.get("stream_url")
        if not stream_url and not data.get("success"):
            continue
        solution = dict(data)
        solution["success"] = True if stream_url else bool(data.get("success"))
        solution["_solver_user_agent"] = result.user_agent or ""
        return solution
    if first_m3u8:
        return {
            "success": True,
            "stream_url": first_m3u8,
            "_solver_user_agent": result.user_agent or "",
        }
    logger.info(
        "Trawl Turnstile: captured response without a stream URL for %s", page_url
    )
    return None
