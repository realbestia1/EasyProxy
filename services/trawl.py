"""On-demand Trawl runner used by the VixSrc and Dropload extractors.

The process is deliberately not started with EasyProxy. A Trawl instance
configured through ``TRAWL_URL`` is used as an external API and never managed
here. Otherwise the local Trawl is spawned lazily on the first operation and
stays running until shutdown. Browsers stay cold/sleeping until requests need
them (cold boot), concurrent requests can use up to the pool size, and idle
browsers retire via the idle timeout.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import shutil
import signal
import subprocess
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlsplit

import aiohttp
import psutil
from services import ram, trawl_install


logger = logging.getLogger(__name__)


class TrawlError(RuntimeError):
    """Raised when the local Trawl process/API cannot solve a request."""


@dataclass(frozen=True)
class TrawlSolution:
    response: str
    status: int
    url: str
    cookies: tuple[dict, ...]
    user_agent: str

    @property
    def cookie_header(self) -> str:
        return "; ".join(
            f"{cookie.get('name')}={cookie.get('value', '')}"
            for cookie in self.cookies
            if cookie.get("name")
        )


@dataclass(frozen=True)
class TrawlScrapeSolution:
    response: str
    status: int
    url: str
    cookies: tuple[dict, ...]
    user_agent: str
    captured_responses: tuple[dict, ...] = ()


def cookie_header_to_list(cookie_header: str | None) -> list[dict]:
    """Convert a normal Cookie header into Trawl's cookie format."""
    cookies = []
    for item in (cookie_header or "").split(";"):
        name, separator, value = item.strip().partition("=")
        if name and separator:
            cookies.append({"name": name.strip(), "value": value.strip()})
    return cookies


def proxy_payload(proxy_url: str) -> dict:
    """Return Trawl's proxy object without leaking credentials in URL logs."""
    parsed = urlsplit(proxy_url)
    payload = {"url": proxy_url}
    if parsed.username and parsed.password and parsed.hostname and parsed.port:
        payload["url"] = f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"
        payload["username"] = parsed.username
        payload["password"] = parsed.password
    return payload


async def _http_json(url: str, payload: dict) -> Any:
    timeout = aiohttp.ClientTimeout(total=_int_env("TRAWL_REQUEST_TIMEOUT", 90))
    try:
        async with aiohttp.ClientSession(
            timeout=timeout,
            headers={"Content-Type": "application/json"},
        ) as http:
            async with http.post(url, json=payload) as response:
                if response.status >= 400:
                    try:
                        error = await response.json(content_type=None)
                        if isinstance(error, dict):
                            message = str(
                                error.get("error") or error.get("message") or "risposta senza dettagli"
                            )[:1500]
                        else:
                            message = str(error or "risposta senza dettagli")[:1500]
                    except (ValueError, AttributeError):
                        message = (await response.text(errors="replace") or "risposta non JSON")[:1500]
                    raise TrawlError(f"Trawl HTTP {response.status}: {message}")
                return await response.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, json.JSONDecodeError) as exc:
        detail = str(exc) or type(exc).__name__
        raise TrawlError(f"Richiesta Trawl fallita [{detail}]") from exc


async def _http_delete(url: str) -> None:
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            async with http.delete(url) as response:
                if response.status not in (200, 204, 404):
                    logger.debug("Trawl: DELETE %s -> HTTP %s", url, response.status)
    except Exception as e:
        logger.debug("Trawl: DELETE %s failed: %r", url, e)


def _int_env(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def _auto_browser_pool_size(cap: int, total_bytes: int | None = None) -> int:
    """Size the browser pool from effective RAM (512 MiB reserve + 768 MiB/browser)."""
    cap = max(1, cap)
    if total_bytes is None:
        try:
            total_bytes = ram.total_bytes()
        except Exception:
            total_bytes = 0
    if not total_bytes or total_bytes <= 0:
        return max(1, min(cap, 2))
    total_mb = int(total_bytes) // (1024 ** 2)
    return max(1, min(cap, (total_mb - 512) // 768))


def _parse_scrape_result(result: dict, fallback_url: str) -> TrawlScrapeSolution:
    raw_html = result.get("html") or ""
    raw_captured = result.get("capturedResponses")
    captured = (
        tuple(item for item in raw_captured if isinstance(item, dict))
        if isinstance(raw_captured, list)
        else ()
    )
    if result.get("error") and not raw_html and not captured and not result.get("statusCode"):
        raise TrawlError(f"Trawl: {result.get('error')}")
    raw_cookies = result.get("cookies")
    return TrawlScrapeSolution(
        response=str(raw_html),
        status=int(result.get("statusCode") or 0),
        url=str(result.get("url") or fallback_url),
        cookies=tuple(
            cookie
            for cookie in (raw_cookies if isinstance(raw_cookies, list) else [])
            if isinstance(cookie, dict)
        ),
        user_agent=str(result.get("userAgent") or ""),
        captured_responses=captured,
    )


class TrawlSession:
    """Retained native Trawl browser session (``/sessions/<id>``)."""

    def __init__(self, base_url: str, session_id: str, max_timeout_ms: int = 30000) -> None:
        self._base_url = base_url.rstrip("/")
        self.session_id = session_id
        self.max_timeout_ms = max_timeout_ms

    @property
    def _url(self) -> str:
        return f"{self._base_url}/sessions/{self.session_id}"

    async def scrape(
        self,
        url: str,
        *,
        capture_responses: tuple[str, ...] = (),
        settle_timeout_ms: int | None = None,
        max_timeout_ms: int | None = None,
        skip_http: bool = True,
        solve_embedded_captchas: bool = False,
        allow_short_content: bool = False,
        headers: dict | None = None,
    ) -> TrawlScrapeSolution:
        payload = {
            "url": url,
            "skipHttp": bool(skip_http),
            "solveEmbeddedCaptchas": bool(solve_embedded_captchas),
            "maxTimeout": int(max_timeout_ms or self.max_timeout_ms),
        }
        if headers:
            payload["headers"] = headers
        if capture_responses:
            payload["captureResponses"] = list(capture_responses)
        if settle_timeout_ms is not None:
            payload["settleTimeout"] = int(settle_timeout_ms)
        if allow_short_content:
            payload["allowShortContent"] = True
        result = await _http_json(self._url + "/scrape", payload)
        if not isinstance(result, dict):
            raise TrawlError("Trawl: risposta non valida")
        return _parse_scrape_result(result, url)

    async def eval(self, expression: str, max_timeout_ms: int | None = None) -> Any:
        result = await _http_json(
            self._url + "/eval",
            {
                "expression": expression,
                "maxTimeout": int(max_timeout_ms or self.max_timeout_ms),
            },
        )
        if isinstance(result, dict):
            if result.get("error") and "value" not in result:
                raise TrawlError(f"Trawl: {result.get('error')}")
            return result.get("value")
        return result

    async def close(self) -> None:
        await _http_delete(self._url)


class TrawlManager:
    def __init__(self) -> None:
        self._start_lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        self._owns_process = False
        self._ready = False
        self._process_output: deque[str] = deque(maxlen=120)
        self._output_task: asyncio.Task | None = None

    @property
    def configured_url(self) -> str:
        configured = os.getenv("TRAWL_URL", "").strip().rstrip("/")
        if configured.endswith("/v1"):
            configured = configured[:-3].rstrip("/")
        return configured

    @property
    def base_url(self) -> str:
        configured = self.configured_url
        if configured:
            return configured
        return f"http://127.0.0.1:{self._int_env('TRAWL_PORT', 8191)}"

    @property
    def api_url(self) -> str:
        return self.base_url + "/v1"

    @property
    def health_url(self) -> str:
        return self.base_url + "/health"

    @staticmethod
    def _int_env(name: str, default: int, minimum: int = 1) -> int:
        return _int_env(name, default, minimum)

    def _command(self) -> list[str] | None:
        configured = os.getenv("TRAWL_COMMAND", "").strip()
        if configured:
            return shlex.split(configured, posix=os.name != "nt")
        script = "/opt/trawl/apps/api/src/index.ts"
        if os.path.isfile(script):
            bun = shutil.which("bun")
            if not bun and os.path.isfile("/usr/local/bin/bun"):
                bun = "/usr/local/bin/bun"
            if bun:
                return [bun, script]
        return trawl_install.command()

    @staticmethod
    def _working_dir(command: list[str]) -> str:
        configured = os.getenv("TRAWL_DIR")
        if configured and os.path.isdir(configured):
            return configured
        if os.path.isdir("/opt/trawl"):
            return "/opt/trawl"
        target = command[0]
        if len(command) > 1:
            runtime = Path(command[0]).stem.lower()
            if runtime in {"bun", "node", "python", "python3"}:
                target = command[1]
        return str(Path(target).resolve().parent)

    async def _api_available(self) -> bool:
        try:
            timeout = aiohttp.ClientTimeout(total=2)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(self.health_url, allow_redirects=False) as response:
                    if response.status != 200:
                        return False
                    payload = await response.json(content_type=None)
                    return isinstance(payload, dict) and payload.get("status") == "ok"
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
            return False

    async def _capture_process_output(self, stream) -> None:
        if stream is None:
            return
        try:
            async for raw_line in stream:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if line:
                    self._process_output.append(line)
        except (asyncio.CancelledError, OSError):
            return

    async def _finish_process_output(self) -> None:
        if self._output_task is None:
            return
        task = self._output_task
        self._output_task = None
        if not task.done():
            task.cancel()
        try:
            await task
        except (asyncio.CancelledError, OSError, Exception):
            pass

    def _process_diagnostic(self) -> str:
        if not self._process_output:
            return ""
        return " | ".join(self._process_output)[-4000:]

    @staticmethod
    def _has_ram_headroom() -> bool:
        """Refuse to spawn Camoufox when the box is almost out of RAM."""
        try:
            available_mb = ram.available_bytes() / (1024 ** 2)
        except Exception:
            return True
        minimum = float(os.getenv("TRAWL_MIN_AVAILABLE_MB", "400"))
        if available_mb < minimum:
            logger.warning(
                "Trawl: only %.0f MB available (need %.0f MB), skipping solver",
                available_mb,
                minimum,
            )
            return False
        return True

    async def _start(self) -> None:
        if self._process is not None and self._process.returncode is None:
            return

        if not self._has_ram_headroom():
            raise TrawlError("low RAM: Trawl skipped")

        command = self._command()
        if not command:
            raise TrawlError(trawl_install.status())
        native = command == trawl_install.command()

        parsed_api = urlparse(self.base_url)
        api_port = parsed_api.port or 8191
        max_timeout = self._int_env("TRAWL_MAX_TIMEOUT_MS", 60000)
        # Home PCs: a full pool waking at once starves the first request.
        pool_cap = self._int_env("TRAWL_BROWSER_POOL_MAX", 2 if native else 8)
        raw_pool_size = os.getenv("TRAWL_BROWSER_POOL_SIZE", "").strip()
        pool_size = 0
        if raw_pool_size and raw_pool_size.lower() != "auto":
            try:
                pool_size = int(raw_pool_size)
            except ValueError:
                pool_size = 0
        if pool_size <= 0:
            pool_size = _auto_browser_pool_size(pool_cap)
        raw_session_max = os.getenv("TRAWL_BROWSER_SESSION_MAX_ENTRIES")
        try:
            session_max_entries = (
                max(1, int(raw_session_max)) if raw_session_max else max(16, pool_size)
            )
        except ValueError:
            session_max_entries = max(16, pool_size)

        env = os.environ.copy()
        env.update(
            {
                "HOST": "127.0.0.1",
                "PORT": str(api_port),
                "SESSION_CACHE_DRIVER": "memory",
                "BROWSER_POOL_SIZE": str(pool_size),
                "BROWSER_IDLE_TIMEOUT_MS": os.getenv(
                    "TRAWL_BROWSER_IDLE_TIMEOUT_MS", "30000"
                ),
                "BROWSER_SESSION_MAX_ENTRIES": str(session_max_entries),
                "BROWSER_COLD_BOOT": os.getenv("TRAWL_BROWSER_COLD_BOOT", "true"),
                "BROWSER_ACQUIRE_TIMEOUT_MS": "30000",
                "BROWSER_RECYCLE_AFTER_CONTEXTS": "8",
                "SCRAPE_MAX_TIMEOUT_MS": str(
                    max(self._int_env("TRAWL_SCRAPE_MAX_TIMEOUT_MS", 90000), max_timeout)
                ),
                "LOG_LEVEL": os.getenv("TRAWL_LOG_LEVEL", "error"),
                "MCP_ENABLED": "false",
                "METRICS_DASHBOARD_ENABLED": "false",
                "TELEMETRY_ENABLED": "false",
                "MITM_ENABLED": "false",
                "WAF_DETECTION_ENABLED": os.getenv("TRAWL_WAF_DETECTION_ENABLED", "false"),
                "TIER1_TRANSPORT": os.getenv("TRAWL_TIER1_TRANSPORT", "wreq"),
                "PROXY_URL": "",
                "NODE_NO_WARNINGS": "1",
                "BUN_DISABLE_CJS": "1",
                "BUN_DEBUG": "0",
                "BUN_DISABLE_SOURCEMAPS": "1",
                "BUN_HTTP_KEEPALIVE": "0",
                "BUN_AGENT_DISABLE": "1",
                "BUN_LOCKFILE_MIGRATION": "false",
                "MIMALLOC_PURGE_DELAY": "0",
            }
        )
        if os.name != "nt":
            env["HOME"] = "/tmp"
        if os.path.isdir("/opt/camoufox"):
            bundled = {
                "CAMOUFOX_INSTALL_DIR": "/opt/camoufox",
                "CAMOUFOX_GEOIP_AUTO_UPDATE": "0",
                "CAMOUFOX_FPGEN_DATA": "/opt/trawl-fpgen",
                "CAMOUFOX_EXECUTABLE_PATH": "/opt/camoufox/camoufox",
                "TRAWL_CAMOUFOX_CACHE_SEED_DIR": "/opt/trawl-browser-cache",
                "POWSOLVE_LIB": "/opt/powsolve/libpowsolve.so",
                "WAFMEOW_PATH": "/opt/trawl-waf/trawl-waf",
            }
            for key, value in bundled.items():
                env[key] = os.getenv(key, value)

        try:
            self._process_output.clear()
            creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            self._process = await asyncio.create_subprocess_exec(
                command[0],
                *command[1:],
                cwd=self._working_dir(command),
                env=env,
                stdin=asyncio.subprocess.PIPE if native else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=os.name != "nt",
                creationflags=creationflags,
            )
            self._owns_process = True
            self._output_task = asyncio.create_task(
                self._capture_process_output(self._process.stdout)
            )
        except (OSError, ValueError) as exc:
            raise TrawlError(f"Avvio Trawl fallito: {exc}") from exc

        deadline = asyncio.get_running_loop().time() + self._int_env(
            "TRAWL_START_TIMEOUT", 30
        )
        while asyncio.get_running_loop().time() < deadline:
            if self._process.returncode is not None:
                await self._finish_process_output()
                diagnostic = self._process_diagnostic()
                suffix = f": {diagnostic}" if diagnostic else ""
                raise TrawlError(
                    f"Trawl terminato subito (exit={self._process.returncode}){suffix}"
                )
            if await self._api_available():
                logger.info(
                    "Trawl avviato on-demand su 127.0.0.1:%s (pool=%s)",
                    api_port,
                    pool_size,
                )
                return
            await asyncio.sleep(0.25)

        raise TrawlError("Timeout avvio API Trawl")

    async def _stop(self) -> None:
        process = self._process
        self._process = None
        owns_process = self._owns_process
        self._owns_process = False
        self._ready = False

        # Snapshot descendants (Camoufox/Firefox, Xvfb, WAF helper) BEFORE
        # terminating the parent: once it exits they get reparented to PID 1.
        tracked_procs: dict[int, psutil.Process] = {}
        if process and owns_process and process.pid:
            try:
                parent_ps = psutil.Process(process.pid)
                for child in parent_ps.children(recursive=True):
                    tracked_procs[child.pid] = child
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                pass

        if process and owns_process and process.returncode is None:
            try:
                if os.name != "nt":
                    os.killpg(process.pid, signal.SIGTERM)
                else:
                    process.terminate()
                await asyncio.wait_for(process.wait(), timeout=3)
            except BaseException:
                if process.returncode is None:
                    try:
                        if os.name != "nt":
                            os.killpg(process.pid, signal.SIGKILL)
                        else:
                            process.kill()
                        await asyncio.wait_for(process.wait(), timeout=2)
                    except BaseException:
                        pass

        descendants = list(tracked_procs.values())
        for descendant in descendants:
            try:
                descendant.terminate()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        if descendants:
            _, alive = psutil.wait_procs(descendants, timeout=2)
            for descendant in alive:
                try:
                    descendant.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            psutil.wait_procs(alive, timeout=2)

        await self._finish_process_output()

        if process and owns_process:
            logger.info("Trawl terminato")

    async def _request(
        self,
        url: str,
        proxy_url: str | None,
        cookie_header: str | None,
        tabs_till_verify: int | None,
    ) -> TrawlSolution:
        payload = {
            "cmd": "request.get",
            "url": url,
            "maxTimeout": self._int_env("TRAWL_MAX_TIMEOUT_MS", 60000),
            "returnOnlyCookies": False,
        }
        if tabs_till_verify is not None:
            payload["solveEmbeddedCaptchas"] = True
        cookies = cookie_header_to_list(cookie_header)
        if cookies:
            payload["cookies"] = cookies
        if proxy_url:
            payload["proxy"] = proxy_payload(proxy_url)

        timeout = aiohttp.ClientTimeout(total=self._int_env("TRAWL_REQUEST_TIMEOUT", 90))
        try:
            async with aiohttp.ClientSession(
                timeout=timeout,
                headers={"Content-Type": "application/json"},
            ) as session:
                async with session.post(self.api_url, json=payload) as response:
                    if response.status >= 400:
                        try:
                            error = await response.json(content_type=None)
                            message = str(error.get("message") or "risposta senza dettagli")[:1500]
                        except (ValueError, AttributeError):
                            message = "risposta non JSON"
                        raise TrawlError(f"Trawl HTTP {response.status}: {message}")
                    response.raise_for_status()
                    result = await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, json.JSONDecodeError) as exc:
            detail = str(exc) or type(exc).__name__
            raise TrawlError(f"Richiesta Trawl fallita [{detail}]") from exc

        if not isinstance(result, dict):
            raise TrawlError("Trawl: risposta non valida")
        if result.get("status") != "ok":
            message = result.get("message") or "risposta non valida"
            raise TrawlError(f"Trawl: {message}")

        raw_solution = result.get("solution") or {}
        raw_cookies = raw_solution.get("cookies") or []
        solution = TrawlSolution(
            response=str(raw_solution.get("response") or ""),
            status=int(raw_solution.get("status") or 200),
            url=str(raw_solution.get("url") or url),
            cookies=tuple(cookie for cookie in raw_cookies if isinstance(cookie, dict)),
            user_agent=str(raw_solution.get("userAgent") or ""),
        )
        if not solution.response and not solution.cookies:
            raise TrawlError("Trawl non ha restituito HTML o cookie")
        return solution

    async def _ensure_running(self) -> bool:
        if self.configured_url:
            return False
        if self._ready and self._process is not None and self._process.returncode is None:
            return True
        async with self._start_lock:
            if self._ready and self._process is not None and self._process.returncode is None:
                return True
            if self._process is not None and self._process.returncode is not None:
                await self._finish_process_output()
                self._process = None
                self._owns_process = False
            self._ready = False
            if not await self._api_available():
                if self._process is not None:
                    await self._stop()
                await self._start()
            self._ready = True
            return True

    async def _run_managed(self, operation):
        await self._ensure_running()
        return await operation()

    async def solve(
        self,
        url: str,
        proxy_url: str | None,
        cookie_header: str | None = None,
        allow_direct: bool = False,
        tabs_till_verify: int | None = None,
    ) -> TrawlSolution:
        """Solve one challenge through the persistent local Trawl process."""
        if not proxy_url and not allow_direct:
            raise TrawlError(
                "Route Trawl assente: direct fallback disabilitato mentre WARP è attivo"
            )
        return await self._run_managed(
            lambda: self._request(url, proxy_url, cookie_header, tabs_till_verify)
        )

    async def _scrape_request(
        self,
        url: str,
        proxy_url: str | None,
        headers: dict | None,
        capture_responses: tuple[str, ...],
        max_timeout_ms: int | None,
        settle_timeout_ms: int | None,
    ) -> TrawlScrapeSolution:
        payload = {
            "url": url,
            "skipHttp": True,
            "solveEmbeddedCaptchas": True,
            "maxTimeout": int(max_timeout_ms or 45000),
        }
        if headers:
            payload["headers"] = headers
        if proxy_url:
            payload["proxy"] = proxy_payload(proxy_url)
        if capture_responses:
            payload["captureResponses"] = list(capture_responses)
        if settle_timeout_ms is not None:
            payload["settleTimeout"] = int(settle_timeout_ms)

        result = await _http_json(self.base_url + "/scrape", payload)
        if not isinstance(result, dict):
            raise TrawlError("Trawl: risposta non valida")
        return _parse_scrape_result(result, url)

    @asynccontextmanager
    async def open_session(
        self,
        *,
        proxy_url: str | None = None,
        keep_page: bool = True,
        allow_direct: bool = True,
        max_timeout_ms: int = 30000,
    ):
        """Keep one Trawl browser session alive; Trawl stays running afterwards."""
        if not proxy_url and not allow_direct:
            raise TrawlError(
                "Route Trawl assente: direct fallback disabilitato mentre WARP è attivo"
            )
        await self._ensure_running()
        session = None
        try:
            session_id = "ep-" + os.urandom(6).hex()
            payload = {"id": session_id, "keepPage": bool(keep_page)}
            if proxy_url:
                payload["proxy"] = proxy_url
            await _http_json(self.base_url + "/sessions", payload)
            session = TrawlSession(self.base_url, session_id, max_timeout_ms)
            yield session
        finally:
            if session is not None:
                try:
                    await session.close()
                except Exception:
                    pass

    async def scrape(
        self,
        url: str,
        proxy_url: str | None,
        allow_direct: bool = False,
        headers: dict | None = None,
        capture_responses: tuple[str, ...] = (),
        max_timeout_ms: int | None = None,
        settle_timeout_ms: int | None = None,
    ) -> TrawlScrapeSolution:
        """Load a page through the native /scrape API on the persistent process."""
        if not proxy_url and not allow_direct:
            raise TrawlError(
                "Route Trawl assente: direct fallback disabilitato mentre WARP è attivo"
            )
        return await self._run_managed(
            lambda: self._scrape_request(
                url,
                proxy_url,
                headers,
                capture_responses,
                max_timeout_ms,
                settle_timeout_ms,
            )
        )

    async def shutdown(self) -> None:
        async with self._start_lock:
            self._ready = False
            await self._stop()


_MANAGER = TrawlManager()


async def solve_cloudflare(
    url: str,
    proxy_url: str | None,
    cookie_header: str | None = None,
    allow_direct: bool = False,
    tabs_till_verify: int | None = None,
) -> TrawlSolution:
    return await _MANAGER.solve(
        url, proxy_url, cookie_header, allow_direct, tabs_till_verify
    )


async def scrape_page(
    url: str,
    proxy_url: str | None,
    allow_direct: bool = False,
    headers: dict | None = None,
    capture_responses: tuple[str, ...] = (),
    max_timeout_ms: int | None = None,
    settle_timeout_ms: int | None = None,
) -> TrawlScrapeSolution:
    return await _MANAGER.scrape(
        url,
        proxy_url,
        allow_direct,
        headers,
        capture_responses,
        max_timeout_ms,
        settle_timeout_ms,
    )


def open_session(**kwargs):
    return _MANAGER.open_session(**kwargs)


async def shutdown_trawl() -> None:
    await _MANAGER.shutdown()
