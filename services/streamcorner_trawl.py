"""Streamcorner resolver over a Trawl browser session.

The site only releases the signed embed URL to a Web Worker running on its own
origin (the worker script checks an anti-tamper token), so plain HTTP cannot
reproduce it. This module opens a retained Trawl page on the site origin,
evaluates the worker handshake from the page context, then reads the ``.m3u8``
from the embed page's captured network responses. The CDN itself is open
(Akamai, no headers required).
"""

from __future__ import annotations

import json
import logging
import os
import re
import time

from services.trawl import open_session

logger = logging.getLogger(__name__)

_PAGE = os.getenv("STREAMCORNER_PAGE", "https://streamcorner.foo/404")
# Worker module that answers ``provider-detail``; the hash follows the build.
_WORKER = os.getenv("STREAMCORNER_WORKER", "/assets/8PK-Pc8f.js")
# Anti-tamper token key the worker expects in the request payload.
_TOKEN_KEY = os.getenv("STREAMCORNER_TOKEN_KEY", "_578b2fe10a09ebdb6f1a71e2")
# Fallback data hosts: the live pool is scraped from the site's own chunks.
_HOSTS = (
    "data.gigav.workers.dev",
    "data.yedmzoa.workers.dev",
    "data.ngagzipx.workers.dev",
    "data.miopks.workers.dev",
    "data.senbon001.workers.dev",
    "data.senbon002.workers.dev",
    "data.senbon003.workers.dev",
    "data.kageyoshi001.workers.dev",
)

_WORKER_BODY = r"""
  const pick = d => {
    const s = d && d.data && d.data.streams && d.data.streams[0];
    return s && s.embed_url ? s.embed_url : null;
  };
  // The data host pool rotates and asset hashes follow the build: read both
  // from the chunks the page already loaded.
  const assets = [];
  for (const entry of performance.getEntriesByType('resource')) {
    if (!entry.name.includes('/assets/') || !entry.name.endsWith('.js')) continue;
    try { assets.push({url: entry.name, text: await (await fetch(entry.name)).text()}); }
    catch (e) { assets.push({url: entry.name, text: ''}); }
  }
  const pool = new Set();
  let workerPath = null;
  let tokenKey = null;
  for (const asset of assets) {
    const text = asset.text;
    for (const m of text.matchAll(/data\.[a-z0-9-]+\.workers\.dev/g)) pool.add(m[0]);
    if (!workerPath) {
      const w = text.match(/new URL\(["']([^"']+\.js)["'],\s*import\.meta\.url\)/);
      if (w) workerPath = new URL(w[1], asset.url).href;
    }
    if (!tokenKey) {
      const k = text.match(/\b(_[a-f0-9]{24}):reducer\b/);
      if (k) tokenKey = k[1];
    }
  }
  workerPath = workerPath || workerDefault;
  tokenKey = tokenKey || tokenDefault;
  const hosts = pool.size ? [...pool].slice(0, 8) : fallback;
  const sr = Array.from(
    crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')
  ).join('');
  const urls = hosts.map(h => `https://${h}/corner?p=${encodeURIComponent(provider)}&id=${encodeURIComponent(id)}`);
  let worker;
  try {
    worker = new Worker(new URL(workerPath, location.href).href + '#' + sr, {type: 'module', name: 'provider-data'});
  } catch (e) {
    return JSON.stringify({error: 'worker create failed: ' + e.message});
  }
  const reply = await new Promise(resolve => {
    const timer = setTimeout(() => resolve({error: 'worker timeout'}), 20000);
    const settle = d => { clearTimeout(timer); resolve(d); };
    worker.onmessage = e => {
      const d = e.data || {};
      if (pick(d) || d.error) { settle(d); return; }
    };
    worker.onerror = e => settle({error: 'worker error: ' + (e.message || '')});
    worker.postMessage([
      tokenKey + ':reducer',
      ['requestId', 1],
      ['requestUrls', urls],
      ['providerId', provider],
      ['providerName', providerName],
      [tokenKey + 'o', 170901792],
      [tokenKey, sr]
    ]);
  });
  try { worker.terminate(); } catch (e) {}
  return JSON.stringify(reply);
"""


def _worker_expression(provider: str, content_id: str) -> str:
    return (
        "(async () => {\n"
        f"  const provider = {json.dumps(provider)};\n"
        f"  const providerName = {json.dumps(provider.upper())};\n"
        f"  const id = {json.dumps(content_id)};\n"
        f"  const workerDefault = {json.dumps(_WORKER)};\n"
        f"  const tokenDefault = {json.dumps(_TOKEN_KEY)};\n"
        f"  const fallback = {json.dumps(list(_HOSTS))};\n"
        f"{_WORKER_BODY}\n"
        "})()"
    )


def _remaining_ms(deadline: float, minimum: int = 1000, maximum: int = 45000) -> int:
    return max(minimum, min(maximum, int((deadline - time.monotonic()) * 1000)))


async def resolve_stream(
    provider: str, content_id: str, timeout: float = 45.0
) -> str | None:
    """Return the CDN ``.m3u8`` for ``provider``/``content_id``, None on failure."""
    try:
        return await _resolve(provider, content_id, timeout)
    except Exception as e:
        logger.warning(
            "Streamcorner resolver: failed for %s/%s: %r", provider, content_id, e
        )
        return None


async def _resolve(provider: str, content_id: str, timeout: float) -> str | None:
    deadline = time.monotonic() + timeout
    async with open_session(
        keep_page=True,
        allow_direct=True,
        max_timeout_ms=max(1000, min(20000, int(timeout * 1000))),
    ) as session:
        page = await session.scrape(
            _PAGE,
            max_timeout_ms=_remaining_ms(deadline, maximum=20000),
            skip_http=True,
            solve_embedded_captchas=False,
        )
        logger.debug("Streamcorner resolver: page loaded (%s)", page.url)
        probe = await session.eval(
            _worker_expression(provider, content_id),
            max_timeout_ms=_remaining_ms(deadline, maximum=40000),
        )
        embed = _extract_embed(probe, provider, content_id)
        if not embed:
            return None
        embed_timeout = _remaining_ms(deadline, maximum=20000)
        embed_page = await session.scrape(
            embed,
            skip_http=True,
            solve_embedded_captchas=False,
            capture_responses=(".m3u8",),
            settle_timeout_ms=min(12000, max(1000, embed_timeout - 3000)),
            max_timeout_ms=embed_timeout,
            allow_short_content=True,
        )
        m3u8 = _extract_manifest(embed_page)
        if m3u8:
            logger.info("Streamcorner resolver: manifest %s", m3u8[:100])
        else:
            logger.warning(
                "Streamcorner resolver: no .m3u8 for %s/%s within %.0fs (status=%s)",
                provider,
                content_id,
                timeout,
                embed_page.status,
            )
        return m3u8


def _extract_embed(probe, provider: str, content_id: str) -> str | None:
    reply = probe
    if isinstance(reply, str):
        try:
            reply = json.loads(reply)
        except ValueError:
            logger.warning("Streamcorner resolver: unparsable worker reply: %s", reply[:300])
            return None
    if not isinstance(reply, dict):
        logger.warning(
            "Streamcorner resolver: worker returned no value: %s", str(probe)[:300]
        )
        return None
    streams = (reply.get("data") or {}).get("streams") or []
    embed = (streams[0] or {}).get("embed_url") if streams else None
    if not embed:
        logger.warning(
            "Streamcorner resolver: no embed_url for %s/%s: %s",
            provider,
            content_id,
            str(probe)[:400],
        )
        return None
    return str(embed)


def _extract_manifest(page) -> str | None:
    for entry in page.captured_responses:
        url = str(entry.get("url") or "")
        if ".m3u8" in url:
            return url
    html = (page.response or "").replace("\\/", "/")
    match = re.search(r"""https?://[^\s"'<>]+\.m3u8[^\s"'<>]*""", html)
    if match:
        return match.group(0)
    return None
