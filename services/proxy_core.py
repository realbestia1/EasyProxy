import asyncio
import gc
import gzip
from contextlib import asynccontextmanager
import hmac
import logging
import os
import re
import secrets
import time
import urllib.parse
import aiohttp
import base64
import hashlib
import socket
import sys
import shutil
import subprocess
import psutil
import config_store
import config as _config
import services.wg_tunnels as wg_tunnels
from services import ram
from services.session_lifetime import retire_session
from services.socks_bridge import close_socks_bridges

import services.proxy_shared as _shared
from services.proxy_shared import (
    logger,
    get_proxy_for_url,
    get_connector_for_proxy,
    get_extractor_proxies,
    mark_proxy_dead,
    BYPASSED_WARP_DOMAINS,
    ClientSession,
    ClientTimeout,
    TCPConnector,
    is_dynamic_warp_bypass_candidate,
    prefer_default_family_for_url,
    resolve_extractor,
)

# Docker keeps the helper at /app/scripts, Termux/native checkouts run it from
# the repository: resolve it relative to the package and always run it through
# /bin/sh (git checkouts do not carry the executable bit).
_PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WARP_CTL_SCRIPT = os.environ.get("WARP_CTL_SCRIPT") or os.path.join(
    _PROJECT_DIR, "scripts", "wireproxy_ctl.sh"
)


def _wireproxy_binary() -> str | None:
    found = shutil.which("wireproxy")
    if found:
        return found
    from pathlib import Path
    bases = []
    if getattr(sys, "frozen", False):
        if hasattr(sys, "_MEIPASS"):
            bases.append(Path(sys._MEIPASS))
        bases.append(Path(sys.executable).parent)
    else:
        bases.append(Path(__file__).resolve().parent.parent)

    for base in bases:
        for candidate in (
            base / "bin" / ("wireproxy.exe" if os.name == "nt" else "wireproxy"),
            base / ("wireproxy.exe" if os.name == "nt" else "wireproxy"),
        ):
            if candidate.is_file():
                return str(candidate)
    return None


class SharedSessionWrapper:
    def __init__(self, session):
        object.__setattr__(self, "_session", session)

    def __getattr__(self, name):
        return getattr(self._session, name)

    def __setattr__(self, name, value):
        setattr(self._session, name, value)

    @property
    def closed(self) -> bool:
        return self._session.closed

    async def close(self):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        pass


class _DrmGate:
    """Admission control based on the RAM actually available right now."""

    def __init__(self, margin: int):
        self.margin = margin
        self.used = 0
        self._cond = asyncio.Condition()

    def _limit(self) -> int:
        available = ram.available_bytes()
        if available:
            return max(0, available - self.margin)
        total = ram.total_bytes()
        return max(64 * 1024 * 1024, int(total * 0.25)) if total else 64 * 1024 * 1024

    async def acquire(self, weight: int) -> int:
        async with self._cond:
            while True:
                limit = self._limit()
                # A single decrypt must always be able to run, even if its
                # estimate exceeds the current headroom.
                if self.used == 0 or self.used + weight <= limit:
                    self.used += weight
                    return weight
                await self._cond.wait()

    async def release(self, weight: int) -> None:
        async with self._cond:
            self.used = max(0, self.used - weight)
            self._cond.notify_all()


class _DrmSlot:
    def __init__(self, limiter, weight):
        self.limiter = limiter
        self.weight = weight
        self.taken = 0

    async def __aenter__(self):
        self.taken = await self.limiter.acquire(self.weight)
        return self

    async def __aexit__(self, *exc):
        await self.limiter.release(self.taken)


class HLSProxyCoreMixin:

    # Extractor polls for the same source+client reuse one playback namespace
    # for this long (matches the 60s per-stream session idle TTL).
    STREAM_KEY_REUSE_SECONDS = 60.0

    # CENC segments are decrypted in parallel by DASH players; each decrypt can
    # hold several full copies of the segment. Admission is weighted by the real
    # segment size and limited by the RAM available right now, so nothing needs
    # to be tuned per host and 4K chunks queue while 1080p ones still run.
    @staticmethod
    def _drm_margin_bytes() -> int:
        """RAM kept free for everything else while decrypting."""
        total = ram.total_bytes()
        if not total:
            return 128 * 1024 * 1024
        return max(128 * 1024 * 1024, int(total * 0.25))

    def _drm_slot(self, size_bytes: int = 0):
        gate = getattr(self, "_drm_gate", None)
        if gate is None:
            gate = self._drm_gate = _DrmGate(self._drm_margin_bytes())
        # The decrypter keeps ~6 full copies of the segment alive at once.
        return _DrmSlot(gate, max(1, int(size_bytes) * 6))

    @staticmethod
    def _pow_search(hmac_hash: str, resource: str, number: str, ts: int, max_iter: int) -> int:
        """CPU-bound PoW search, intended for run_in_executor."""
        import hashlib as _hl
        for i in range(max_iter):
            combined = f"{hmac_hash}{resource}{number}{ts}{i}"
            md5_hash = _hl.md5(combined.encode("utf-8")).hexdigest()
            prefix_value = int(md5_hash[:4], 16)
            if prefix_value < 0x1000:
                return i
        return 0

    async def shorten_hls_url(self, url: str) -> str:
        """Codifica l'URL direttamente in base64 (nessuna memoria usata per mappe)."""
        if not url:
            return ""
        encoded = base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")
        return f"u_{encoded}"

    async def start_tasks(self):
        """Starts background tasks for the proxy."""
        if any(not task.done() for task in self._background_tasks):
            return
        self._last_warp_reconnect_time = time.time()  # ponytail: startup cooldown to allow initial handshake
        self._background_tasks = {
            asyncio.create_task(self._update_latest_version()),
            asyncio.create_task(self._cleanup_stale_sessions()),
            asyncio.create_task(self._warp_keepalive()),
        }
        if _shared.ENABLE_WARP:
            asyncio.create_task(self._ensure_wireproxy_running())

    async def _cleanup_stale_sessions(self):
        """Periodic cleanup of stale CDN tokens and idle proxy sessions to prevent memory accumulation when idle."""
        while True:
            try:
                await asyncio.sleep(60)
                now = time.time()
                
                # 1. Clean up stale HLS/CDN tokens (>300s)
                stale_tokens = [
                    k for k, t in getattr(self, '_renewed_cdn_token_atimes', {}).items()
                    if now - t > 300
                ]
                for k in stale_tokens:
                    self._renewed_cdn_tokens.pop(k, None)
                    self._renewed_cdn_token_atimes.pop(k, None)
                    logger.debug("🧹 Cleaned stale CDN token: %s", k[:8])

                # 2. Clean up idle proxy sessions (>60s)
                if hasattr(self, "_proxy_sessions") and hasattr(self, "_proxy_session_atimes"):
                    _warp_url = _shared.WARP_PROXY_URL
                    stale_proxies = [
                        p for p, t in list(self._proxy_session_atimes.items())
                        if now - t > 60 and p != _warp_url
                    ]
                    for p in stale_proxies:
                        p_sess = self._proxy_sessions.pop(p, None)
                        self._proxy_session_atimes.pop(p, None)
                        if p_sess and not p_sess.closed:
                            retire_session(self, p_sess)
                            logger.info(f"[NET] Closed idle proxy session: {p}")

                # Keep independent WARP connector pools for concurrent media
                # streams.  A stale/busy connector must not stall another
                # stream that happens to use the same WARP proxy URL.
                stream_sessions = getattr(self, "_stream_proxy_sessions", None)
                stream_atimes = getattr(self, "_stream_proxy_session_atimes", None)
                if stream_sessions is not None and stream_atimes is not None:
                    stale_streams = [
                        key for key, t in list(stream_atimes.items())
                        if now - t > 60
                    ]
                    for key in stale_streams:
                        p_sess = stream_sessions.pop(key, None)
                        stream_atimes.pop(key, None)
                        if p_sess and not p_sess.closed:
                            retire_session(self, p_sess)
                            logger.info("[NET] Closed idle media session: %s", key[1])

                # 3. Close shared session if idle >30s
                _session_atime = getattr(self, "_session_atime", 0)
                if _session_atime and now - _session_atime > 30:
                    if self.session and not self.session.closed:
                        retire_session(self, self.session)
                        logger.info("[NET] Closed idle shared session (idle %.0fs)", now - _session_atime)
                    self.session = None
                    if self.flex_session and not self.flex_session.closed:
                        retire_session(self, self.flex_session)
                        logger.info("[NET] Closed idle flex session (idle %.0fs)", now - _session_atime)
                    self.flex_session = None

                # 3b. Close retired extractors older than 60s
                if hasattr(self, "_retired_extractors") and self._retired_extractors:
                    atimes = getattr(self, "_retired_extractor_atimes", None)
                    if atimes is None:
                        atimes = self._retired_extractor_atimes = {}
                    still_retired = []
                    for ext in self._retired_extractors:
                        t = atimes.setdefault(id(ext), now)
                        if now - t > 60:
                            if hasattr(ext, "close"):
                                try:
                                    await ext.close()
                                except Exception:
                                    pass
                            atimes.pop(id(ext), None)
                        else:
                            still_retired.append(ext)
                    self._retired_extractors = still_retired

                # 4. Compact Windows heap to release freed pages
                await self._compact_heap()

                # 5. WireProxy is a Go process: closed sockets can leave heap
                # pages in its RSS. Recycle only after real WARP inactivity;
                # health probes do not count as playback activity.
                await self._recycle_idle_warp(time.monotonic())

            except Exception as e:
                logger.error("Cleanup stale sessions error: %s", e)
                await asyncio.sleep(10)

    async def _compact_heap(self):
        """Release freed heap pages back to the OS (Linux: malloc_trim, Windows: HeapCompact)."""
        try:
            gc.collect()
            import ctypes
            import platform
            if platform.system() == "Windows":
                ctypes.windll.kernel32.HeapCompact(
                    ctypes.windll.kernel32.GetProcessHeap(), 0
                )
            else:
                try:
                    libc = ctypes.CDLL("libc.so.6")
                    libc.malloc_trim(0)
                except Exception:
                    pass
        except Exception:
            pass

    @staticmethod
    def _warp_established_connections() -> int | None:
        """Count clients currently connected to WireProxy's SOCKS listener."""
        paths = ("/proc/net/tcp", "/proc/net/tcp6")
        if not any(os.path.exists(path) for path in paths):
            return None
        count = 0
        try:
            for path in paths:
                if not os.path.exists(path):
                    continue
                with open(path, "r", encoding="ascii") as source:
                    for line in source:
                        fields = line.split()
                        if len(fields) > 3 and fields[1].rsplit(":", 1)[-1].upper() == "0438" and fields[3] == "01":
                            count += 1
        except (OSError, UnicodeError):
            return None
        return count

    async def _recycle_idle_warp(self, now: float) -> None:
        """Restart WireProxy after idle to return retained Go heap to the OS."""
        if not _shared.ENABLE_WARP:
            return
        last_activity = getattr(_config, "WARP_LAST_ACTIVITY", 0.0)
        if not last_activity or now - last_activity < 120:
            return
        if self._warp_established_connections() != 0:
            return
        lock = getattr(self, "_warp_idle_recycle_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._warp_idle_recycle_lock = lock
        async with lock:
            last_activity = getattr(_config, "WARP_LAST_ACTIVITY", 0.0)
            if not last_activity or time.monotonic() - last_activity < 120:
                return
            if self._warp_established_connections() != 0:
                return
            warp_url = _shared.WARP_PROXY_URL
            await self._invalidate_proxy_session(
                warp_url,
                invalidate_streams=True,
            )
            try:
                rc = await self._run_warp_control("restart")
            except (FileNotFoundError, asyncio.TimeoutError, OSError) as exc:
                logger.warning("[NET] Idle WireProxy recycle failed: %s", exc)
                return
            if rc == 0:
                if await self._wait_for_warp_socket():
                    _config.WARP_LAST_ACTIVITY = 0.0
                    logger.info("[NET] Recycled idle WireProxy after 120s; WARP sockets/RSS reset")
                else:
                    logger.warning("[NET] WireProxy restarted but SOCKS port 1080 did not recover")
            else:
                logger.warning("[NET] Idle WireProxy recycle returned code %s", rc)

    @staticmethod
    async def _wait_for_warp_socket(timeout: float = 20.0) -> bool:
        """Wait until the restarted WireProxy SOCKS listener accepts clients."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection("127.0.0.1", 1080), timeout=1.0
                )
                writer.close()
                await writer.wait_closed()
                return True
            except (OSError, asyncio.TimeoutError):
                await asyncio.sleep(0.25)
        return False


    async def _ensure_wireproxy_running(self):
        try:
            state, _ = await self._wireproxy_process_state()
            if state != "up":
                rc = await self._run_warp_control("start")
                if rc == 0:
                    logger.info("Auto-started userspace wireproxy for WARP")
        except Exception as e:
            logger.warning("Could not auto-start wireproxy: %s", e)

    async def _wireproxy_process_state(self) -> tuple[str, str]:
        """Return wireproxy process state without confusing it with tunnel state."""
        if os.name == "nt" or not os.path.exists("/bin/sh"):
            target_name = "wireproxy.exe" if os.name == "nt" else "wireproxy"
            for p in psutil.process_iter(['name', 'cmdline']):
                try:
                    if p.info['name'] and target_name in p.info['name'].lower():
                        cmd = " ".join(p.info.get('cmdline') or []).lower()
                        if "warp_wireproxy" in cmd or "warp.conf" in cmd:
                            return "up", "status=running"
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            return "down", "process not running"

        control_script = WARP_CTL_SCRIPT
        if not os.path.exists(control_script):
            return "unknown", "control script unavailable"
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                "/bin/sh",
                control_script,
                "status",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=3)
            detail = (stdout or stderr).decode("utf-8", "replace").strip()
            if proc.returncode == 0:
                return "up", detail or "status=running"
            return "down", detail or f"status exit={proc.returncode}"
        except asyncio.TimeoutError:
            if proc and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            return "unknown", "status check timeout"
        except asyncio.CancelledError:
            if proc and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            raise
        except Exception as exc:
            return "unknown", f"status check error={type(exc).__name__}"

    @staticmethod
    def _wireproxy_log_tail(limit: int = 8) -> str:
        """Flatten the last wireproxy log lines into one short reason suffix."""
        path = os.getenv("WG_LOG_FILE") or "/var/log/wireproxy.log"
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()[-limit:]
        except OSError:
            return ""
        text = " | ".join(" ".join(line.split()) for line in lines if line.strip())
        return text[:400]

    async def _probe_warp(self, timeout_sec: float = 8.0) -> tuple[bool, str]:
        """Check wireproxy process, SOCKS listener, and real WARP HTTP path."""
        _ENABLE_WARP = _shared.ENABLE_WARP
        _WARP_PROXY_URL = _shared.WARP_PROXY_URL
        if not _ENABLE_WARP or not _WARP_PROXY_URL:
            self._warp_ip = ""
            return False, "WARP disabled or proxy URL missing"

        self._warp_ip = ""

        process_state, process_detail = await self._wireproxy_process_state()
        down_log = ""
        if process_state == "down":
            tail = self._wireproxy_log_tail()
            if tail:
                down_log = f" log={tail}"
        socket_error = None
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", 1080),
                timeout=min(3.0, timeout_sec),
            )
            writer.close()
            await writer.wait_closed()
        except Exception as exc:
            socket_error = type(exc).__name__

        if socket_error:
            component = "wireproxy_process" if process_state == "down" else "wireproxy_socket"
            return False, (
                f"component={component} process={process_state}({process_detail}) "
                f"socks=down error={socket_error}{down_log}"
            )

        try:
            connector = get_connector_for_proxy(
                _WARP_PROXY_URL, limit=0, health_check=True
            )
            timeout = ClientTimeout(total=timeout_sec)
            async with ClientSession(connector=connector, timeout=timeout) as session:
                async with session.get("https://www.cloudflare.com/cdn-cgi/trace") as resp:
                    body = await resp.text()

            trace = {
                line.split("=", 1)[0].strip(): line.split("=", 1)[1].strip()
                for line in body.splitlines()
                if "=" in line
            }
            warp_state = trace.get("warp", "").lower()
            if resp.status != 200:
                return False, (
                    f"component=warp_tunnel process={process_state} socks=up "
                    f"http_status={resp.status}{down_log}"
                )
            if warp_state not in {"on", "plus"}:
                return False, (
                    f"component=warp_tunnel process={process_state} socks=up "
                    f"warp={warp_state or 'unknown'}{down_log}"
                )

            self._warp_ip = trace.get("ip", "")
            return True, (
                f"process={process_state} socks=up warp={warp_state} "
                f"ip={self._warp_ip or 'unknown'}"
            )
        except Exception as exc:
            detail = " ".join(str(exc).split())[:240]
            suffix = f" detail={detail}" if detail else ""
            return False, (
                f"component=warp_tunnel process={process_state} socks=up "
                f"error={type(exc).__name__}{suffix}{down_log}"
            )

    async def _probe_warp_external(self) -> tuple[bool, str]:
        """Fail only when two unrelated hosts are unreachable through WARP.

        Under load single connections stall for ~10s on a working tunnel, and a
        restart drops every active stream.
        """
        healthy, reason = await self._probe_warp_host("https://www.google.com/generate_204")
        if not healthy:
            healthy, reason = await self._probe_warp_host("https://captive.apple.com/")
        return healthy, reason

    async def _probe_warp_host(self, url: str, timeout_sec: float = 10.0) -> tuple[bool, str]:
        """Reach a non-Cloudflare host through WARP.

        A degraded wireproxy keeps answering cdn-cgi/trace quickly while every
        other new connection stalls ~12s in the handshake, so the trace probe
        alone never triggers a reconnect.
        """
        started = time.monotonic()

        async def fetch():
            connector = get_connector_for_proxy(
                _shared.WARP_PROXY_URL, limit=0, health_check=True
            )
            async with ClientSession(
                connector=connector, timeout=ClientTimeout(total=timeout_sec)
            ) as session:
                async with session.get(url) as resp:
                    await resp.read()

        task = asyncio.ensure_future(fetch())
        # A stalled SOCKS handshake ignores both ClientTimeout and cancellation
        # until python-socks' own 60s timeout: stop waiting, let it expire alone.
        done, _ = await asyncio.wait({task}, timeout=timeout_sec)
        if not done:
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
            task.cancel()
            return False, (
                f"component=warp_tunnel external={url} error=TimeoutError "
                f"after {timeout_sec:.0f}s"
            )
        try:
            task.result()
            # Any HTTP answer proves the tunnel carries external traffic.
            return True, f"external=ok {time.monotonic() - started:.1f}s"
        except Exception as exc:
            return False, (
                f"component=warp_tunnel external={url} error={type(exc).__name__} "
                f"after {time.monotonic() - started:.1f}s"
            )

    async def _warp_keepalive(self):
        """Probe WARP periodically and reconnect after consecutive failures."""
        consecutive_failures = 0
        while True:
            try:
                await asyncio.sleep(30)
                if not _shared.ENABLE_WARP or not _shared.WARP_PROXY_URL:
                    consecutive_failures = 0
                    continue

                healthy, reason = await self._probe_warp(timeout_sec=12)
                if healthy:
                    healthy, reason = await self._probe_warp_external()
                if healthy:
                    if consecutive_failures:
                        logger.warning(
                            "WARP health recovered after %s failed probe(s)",
                            consecutive_failures,
                        )
                    consecutive_failures = 0
                    continue

                consecutive_failures += 1
                logger.warning(
                    "WARP health check failed (%s/2): %s",
                    consecutive_failures,
                    reason,
                )
                if consecutive_failures < 2:
                    continue
                # A slow-but-working tunnel must not be restarted every minute.
                if "external=" in reason and time.time() - getattr(
                    self, "_last_warp_reconnect_time", 0
                ) < 180:
                    continue

                result = await self.reconnect_warp()
                message = result.get("message", "")
                if result.get("status") == "ok" and message == "WARP userspace tunnel reconnected":
                    logger.warning("WARP auto-reconnect succeeded")
                    consecutive_failures = 0
                else:
                    logger.warning("WARP auto-reconnect skipped/failed: %s", message or result)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("WARP keepalive error: %s", e)
                await asyncio.sleep(10)

    async def is_warp_healthy(self, timeout_sec: float = 3.0) -> bool:
        """Fast check if WARP proxy socket and HTTP connectivity are working."""
        healthy, _reason = await self._probe_warp(timeout_sec=timeout_sec)
        return healthy

    async def _restart_warp_if_socket_unhealthy(self, reason: str) -> bool:
        """Recover a stalled local WireProxy listener without masking origin errors."""
        if not any(
            marker in reason
            for marker in ("component=wireproxy_socket", "component=wireproxy_process")
        ):
            return False

        result = await self.reconnect_warp()
        if (
            result.get("status") == "ok"
            and result.get("message") == "WARP userspace tunnel reconnected"
        ):
            logger.warning("WARP socket recovery restarted wireproxy")
            return True

        logger.warning(
            "WARP socket recovery skipped/failed: %s",
            result.get("message") or result,
        )
        return False

    async def get_warp_status(self) -> str:
        """Return cached WARP status; avoid probing SOCKS on every admin poll."""
        if not _shared.ENABLE_WARP or not _shared.WARP_PROXY_URL:
            self.warp_status = "Disabled"
            self._warp_ip = ""
            self._warp_status_reason = "WARP disabled or proxy URL missing"
            self._warp_status_checked_at = time.monotonic()
            return self.warp_status

        now = time.monotonic()
        if (
            self.warp_status in {"Connected", "Disconnected"}
            and now - getattr(self, "_warp_status_checked_at", 0.0) < 15.0
        ):
            return self.warp_status

        healthy, _reason = await self._probe_warp(timeout_sec=10)
        self.warp_status = "Connected" if healthy else "Disconnected"
        self._warp_status_reason = _reason
        self._warp_status_checked_at = time.monotonic()
        return self.warp_status

    async def _run_warp_control(self, action: str) -> int:
        """Run one WARP control action at a time.

        Two overlapping restarts leave an orphan on port 1080 and a stale PID
        file, after which every later restart silently does nothing.
        """
        lock = getattr(self, "_warp_control_lock", None)
        if lock is None:
            lock = self._warp_control_lock = asyncio.Lock()
        async with lock:
            return await self._run_warp_control_unlocked(action)

    async def _run_warp_control_unlocked(self, action: str) -> int:
        if os.name == "nt" or not os.path.exists("/bin/sh"):
            wp_bin = _wireproxy_binary()
            if not wp_bin:
                logger.warning("wireproxy binary not found in PATH or bin/")
                return 127

            conf_path = os.path.join(config_store.CONFIG_DIR, "warp_wireproxy.conf")
            if not os.path.isfile(conf_path):
                bundled_conf = os.path.join(getattr(sys, "_MEIPASS", _PROJECT_DIR), "data", "warp_wireproxy.conf")
                if os.path.isfile(bundled_conf):
                    try:
                        os.makedirs(config_store.CONFIG_DIR, exist_ok=True)
                        shutil.copy2(bundled_conf, conf_path)
                    except Exception as e:
                        logger.warning("Failed to copy bundled warp_wireproxy.conf: %s", e)
                elif os.path.isfile(os.path.join(config_store.CONFIG_DIR, "warp.conf")):
                    try:
                        from services.wg_tunnels import prepare_wireproxy_conf
                        prepare_wireproxy_conf(os.path.join(config_store.CONFIG_DIR, "warp.conf"), conf_path, 1080)
                    except Exception as e:
                        logger.warning("Failed to prepare warp_wireproxy.conf: %s", e)
                        return 1
                else:
                    logger.warning("No warp configuration found in %s", config_store.CONFIG_DIR)
                    return 1

            if action in ("stop", "restart"):
                target = "wireproxy.exe" if os.name == "nt" else "wireproxy"
                for p in psutil.process_iter(['name', 'cmdline']):
                    try:
                        if p.info['name'] and target in p.info['name'].lower():
                            cmd = " ".join(p.info.get('cmdline') or []).lower()
                            if "warp_wireproxy" in cmd or "warp.conf" in cmd:
                                p.terminate()
                            try:
                                p.wait(timeout=2)
                            except (psutil.TimeoutExpired, psutil.Error):
                                p.kill()
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass
                if action == "stop":
                    return 0
                await asyncio.sleep(0.5)

            if action in ("start", "restart"):
                try:
                    subprocess.Popen(
                        [wp_bin, "-c", conf_path],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                    )
                    return 0
                except Exception as exc:
                    logger.warning("Failed to start wireproxy: %s", exc)
                    return 1
            return 0

        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                "/bin/sh",
                WARP_CTL_SCRIPT,
                action,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                # Trying all four WARP ports takes about 30s.
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=45)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                logger.warning("WARP control %s timed out", action)
                return 124
            rc = proc.returncode
            if rc != 0:
                detail = (stderr or stdout or b"").decode("utf-8", "replace").strip()
                logger.warning(
                    "WARP control %s failed (rc=%s): %s",
                    action,
                    rc,
                    detail[-500:] or "no output",
                )
            return rc
        except asyncio.CancelledError:
            if proc and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            raise
        except OSError as exc:
            logger.warning("WARP control %s failed: %s", action, exc)
            return 127

    async def reconnect_warp(self, force: bool = False) -> dict:
        """Restart wireproxy and verify the WARP path after reconnect."""
        if not hasattr(self, "_warp_reconnect_lock"):
            self._warp_reconnect_lock = asyncio.Lock()

        now = time.time()
        last_reconnect = getattr(self, "_last_warp_reconnect_time", 0)
        if not force and now - last_reconnect < 60:
            return {"status": "ok", "message": "Cooldown active"}
        if self._warp_reconnect_lock.locked():
            return {"status": "ok", "message": "Reconnect already in progress"}

        async with self._warp_reconnect_lock:
            self._last_warp_reconnect_time = time.time()
            try:
                rc = await self._run_warp_control("restart")
                if rc != 0:
                    return {"status": "error", "message": "wireproxy restart failed"}
                # The control script returns as soon as wireproxy is spawned;
                # probing now races the SOCKS listener bind.
                if not await self._wait_for_warp_socket(timeout=10.0):
                    return {
                        "status": "error",
                        "message": "wireproxy restarted but SOCKS port 1080 did not come up",
                    }
                healthy, reason = await self._probe_warp(timeout_sec=8)
                self.warp_status = "Connected" if healthy else "Disconnected"
                self._warp_status_reason = reason
                self._warp_status_checked_at = time.monotonic()
                if healthy:
                    return {"status": "ok", "message": "WARP userspace tunnel reconnected"}
                return {
                    "status": "error",
                    "message": f"wireproxy restart completed but WARP probe failed: {reason}",
                }
            except (FileNotFoundError, asyncio.TimeoutError) as exc:
                return {"status": "error", "message": f"WARP reconnect failed: {exc}"}

    async def _stop_warp_proxy(self):
        try:
            self._last_warp_reconnect_time = 0.0
            await self._run_warp_control("stop")
        except Exception as exc:
            logger.debug("WARP userspace process already stopped: %s", exc)

    async def _update_latest_version(self):
        """Periodically checks GitHub for the latest version in the background."""
        while True:
            try:
                await self._refresh_latest_version()
            except Exception as e:
                logger.error("Version check error: %s", e)
            await asyncio.sleep(3600)

    async def _refresh_latest_version(self):
        """Checks GitHub config.py for the latest version with cache busting.
        Can be called on-demand (e.g. on page refresh).
        Uses its own temporary session to avoid resetting the shared session idle timer.
        """
        lock = getattr(self, "_latest_version_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._latest_version_lock = lock

        # Serialize foreground page loads and the background check. The old
        # implementation marked the check as complete before doing I/O, so a
        # page could render "Checking..." while another task was still fetching.
        async with lock:
            now = time.monotonic()
            checked_at = getattr(self, "_latest_version_checked_at", 0.0)
            if checked_at > 0.0 and now - checked_at < 3600.0:
                if self.latest_version == "Checking...":
                    self.latest_version = "Unknown"
                return

            try:
                cache_buster = int(time.time())
                url = f"https://raw.githubusercontent.com/realbestia1/EasyProxy/main/config.py?t={cache_buster}"

                connector = TCPConnector(limit=1, limit_per_host=1, keepalive_timeout=5)
                timeout = ClientTimeout(total=5)
                async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
                    async with session.get(url, timeout=2) as resp:
                        if resp.status == 200:
                            text = await resp.text()
                            match = re.search(r'APP_VERSION\s*=\s*["\']([^"\']+)["\']', text)
                            if match:
                                new_version = match.group(1)
                                if self.latest_version != new_version:
                                    self.latest_version = new_version
                                    logger.info(f"🆕 Latest version updated: {self.latest_version}")
                            else:
                                self.latest_version = "Unknown"
                        else:
                            self.latest_version = "Error"
            except Exception as e:
                self.latest_version = "Unknown"
                logger.debug(f"Version check skipped or failed: {e}")
            finally:
                self._latest_version_checked_at = time.monotonic()

    @staticmethod
    def _png_trailing_ts(content: bytes) -> bytes | None:
        """TS packet(s) appended after the PNG IEND chunk (daddyliveplayer.st)."""
        off = 8
        while off + 8 <= len(content):
            length = int.from_bytes(content[off:off + 4], "big")
            kind = content[off + 4:off + 8]
            off += 8 + length + 4
            if kind == b"IEND":
                tail = content[off:]
                if len(tail) > 188 and tail[0] == 0x47 and tail[188] == 0x47:
                    return tail
                return None
            if length > len(content) - off:
                return None
        return None

    @staticmethod
    def _png_itxt_ts(content: bytes) -> bytes | None:
        """TS packets wrapped in PNG iTXt chunks (Matchora / CanvasLoader steganography)."""
        off = 8
        parts = []
        c_len = len(content)
        while off + 12 <= c_len:
            length = int.from_bytes(content[off:off + 4], "big")
            kind = content[off + 4:off + 8]
            s = off + 8
            e = s + length
            if e + 4 > c_len:
                break
            if kind == b"iTXt":
                chunk = content[s:e]
                z = chunk.find(b"\x00")
                if z != -1 and chunk.startswith(b"payload-"):
                    try:
                        idx = int(chunk[8:z].decode("latin1"))
                        c = chunk[z + 1]
                        z2 = chunk.find(b"\x00", z + 3)
                        z3 = chunk.find(b"\x00", z2 + 1)
                        if z3 != -1:
                            payload_data = chunk[z3 + 1:]
                            parts.append((idx, c, payload_data))
                    except Exception:
                        pass
            off = e + 4

        if not parts:
            return None

        parts.sort(key=lambda x: x[0])
        import zlib
        import base64
        bufs = []
        for idx, c, d in parts:
            if c == 1:
                try:
                    bufs.append(zlib.decompress(d))
                except Exception:
                    try:
                        bufs.append(zlib.decompress(d, -15))
                    except Exception:
                        return None
            else:
                bufs.append(d)

        try:
            full_b64 = b"".join(bufs)
            video_bytes = base64.b64decode(full_b64)
            if len(video_bytes) > 188 and video_bytes[0] == 0x47 and video_bytes[188] == 0x47:
                return video_bytes
        except Exception:
            return None
        return None

    @staticmethod
    def _webp_exif_ts(content: bytes) -> bytes | None:
        """TS packet(s) stored in the WebP EXIF chunk (daddyliveplayer.st)."""
        off = 12
        while off + 8 <= len(content):
            kind = content[off:off + 4]
            length = int.from_bytes(content[off + 4:off + 8], "little")
            off += 8
            if off + length > len(content):
                return None
            if kind == b"EXIF":
                data = content[off:off + length]
                if len(data) > 188 and data[0] == 0x47 and data[188] == 0x47:
                    return bytes(data)
                return None
            off += length + (length & 1)
        return None

    @staticmethod
    def _ts_payload_offset(data: bytes | None, packets: int = 5) -> int | None:
        """First offset whose 0x47 sync repeats for `packets` 188-byte packets."""
        if not data or len(data) < 188 * packets:
            return None
        limit = len(data) - 188 * (packets - 1)
        pos = data.find(b"\x47")
        while pos != -1 and pos < limit:
            if all(data[pos + 188 * k] == 0x47 for k in range(1, packets)):
                return pos
            pos = data.find(b"\x47", pos + 1)
        return None

    @classmethod
    def _extract_ts_blocks(cls, data: bytes, start: int) -> bytes:
        """Concatenate 188-byte packets, skipping provider block separators."""
        out = bytearray()
        pos = start
        size = len(data)
        while pos is not None and pos + 188 <= size:
            while pos + 188 <= size and data[pos] == 0x47:
                out += data[pos:pos + 188]
                pos += 188
            if pos + 188 > size:
                break
            nxt = cls._ts_payload_offset(data[pos:], packets=5)
            if nxt is None:
                break
            pos += nxt
        return bytes(out)

    @staticmethod
    def _gif_ts(content: bytes) -> bytes | None:
        """Unwrap MPEG-TS hidden in GIF87a/GIF89a pixels behind TIKTIKGF."""
        try:
            import io
            from PIL import Image

            img = Image.open(io.BytesIO(content))
            pix = img.convert("RGB").tobytes()[0::3]
        except Exception:
            return None
        out = bytearray()
        pos = 0
        n = len(pix)
        while pos < n:
            ff = pix.find(0xFF, pos)
            if ff == -1 or ff + 1 >= n:
                out.extend(pix[pos : n if ff == -1 else ff + 1])
                break
            if ff > pos:
                out.extend(pix[pos:ff])
            nxt = pix[ff + 1]
            out.append(0xFF if nxt == 0x01 else (0x31 if nxt == 0x02 else nxt))
            pos = ff + 2
        idx = out.find(b"TIKTIKGF")
        if idx < 0 or idx + 12 > len(out):
            return None
        length = int.from_bytes(out[idx + 8 : idx + 12], "big")
        if length <= 0 or idx + 12 + length > len(out):
            return None
        try:
            ts = gzip.decompress(bytes(out[idx + 12 : idx + 12 + length]))
        except Exception:
            return None
        if len(ts) > 188 and ts[0] == 0x47 and ts[188] == 0x47:
            return ts
        return None

    @staticmethod
    def _is_image_magic(data: bytes) -> bool:
        """True if data starts with PNG, RIFF....WEBP, or GIF87a/GIF89a."""
        return _shared.is_image_magic(data)

    @staticmethod
    def _unwrap_image_ts_payload(content: bytes) -> bytes | None:
        """Recover raw MPEG-TS wrapped in an image container.

        daddyliveplayer.st / dlive.sx / dembed.st obfuscate premium channels by
        shipping segments as WebP/PNG/GIF images.
        """
        if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
            return HLSProxyCoreMixin._webp_exif_ts(content)
        if content[:6] in (b"GIF87a", b"GIF89a"):
            return HLSProxyCoreMixin._gif_ts(content)
        is_png = content.startswith(b"\x89PNG\r\n\x1a\n")

        if is_png:
            itxt = HLSProxyCoreMixin._png_itxt_ts(content)
            if itxt is not None:
                return itxt

            trailing = HLSProxyCoreMixin._png_trailing_ts(content)
            if trailing is not None:
                return trailing

            try:
                import io
                from PIL import Image
                img = Image.open(io.BytesIO(content))
                raw = img.tobytes() if img.mode == "RGB" else img.convert("RGB").tobytes()
            except Exception:
                raw = None
            if raw is not None:
                # 1. Look for TIKTIKPX or TIKTIKTSGZ in decompressed image pixels
                for magic in (b"TIKTIKPX", b"TIKTIKTSGZ"):
                    m_idx = raw.find(magic)
                    if m_idx != -1:
                        pay = raw[m_idx + len(magic):]
                        gz = None
                        if len(pay) >= 6 and pay[4:6] == b"\x1f\x8b":
                            length = int.from_bytes(pay[:4], "big")
                            gz = pay[4:4 + length] if 2 <= length <= len(pay) - 4 else pay[4:]
                        elif len(pay) >= 2 and pay[:2] == b"\x1f\x8b":
                            gz = pay
                        if gz:
                            try:
                                ts = gzip.decompress(gz)
                            except Exception:
                                ts = None
                            if ts is not None and len(ts) > 188 and ts[0] == 0x47 and ts[188] == 0x47:
                                return ts

                raw_idx = raw.find(b"TIKTIKRAW")
                if raw_idx != -1:
                    ts = raw[raw_idx + len(b"TIKTIKRAW"):]
                    if len(ts) > 188 and ts[0] == 0x47 and ts[188] == 0x47:
                        return bytes(ts)

                offset = HLSProxyCoreMixin._ts_payload_offset(raw)
                if offset is not None:
                    ts = HLSProxyCoreMixin._extract_ts_blocks(raw, offset)
                    if len(ts) > 188 * 4:
                        logger.debug(
                            "Unwrapped %d TS bytes from PNG pixels at offset %d (%d -> %d bytes)",
                            len(ts), offset, len(content), len(ts),
                        )
                        return ts
            # PNG without a recognized payload: fall through to the raw
            # magic / generic sync scan below (mirrors the JS unwrapper,
            # which keeps searching TRAW/TSGZ/0x47 on the raw file bytes).

        # Search TIKTIKPX or TIKTIKTSGZ directly on content bytes
        for magic in (b"TIKTIKPX", b"TIKTIKTSGZ"):
            m_idx = content.find(magic)
            if m_idx != -1:
                pay = content[m_idx + len(magic):]
                gz = None
                if len(pay) >= 6 and pay[4:6] == b"\x1f\x8b":
                    length = int.from_bytes(pay[:4], "big")
                    gz = pay[4:4 + length] if 2 <= length <= len(pay) - 4 else pay[4:]
                elif len(pay) >= 2 and pay[:2] == b"\x1f\x8b":
                    gz = pay
                if gz:
                    try:
                        ts = gzip.decompress(gz)
                    except Exception:
                        ts = None
                    if ts is not None and len(ts) > 188 and ts[0] == 0x47 and ts[188] == 0x47:
                        return ts

        # Raw TS behind the "TIKTIKRAW" magic (JS: TRAW, first byte 0x47).
        # Require the +188 sync as well to avoid false positives.
        traw = content.find(b"TIKTIKRAW")
        if traw != -1:
            ts = content[traw + len(b"TIKTIKRAW"):]
            if len(ts) > 188 and ts[0] == 0x47 and ts[188] == 0x47:
                return bytes(ts)

        # Gzip TS behind the "TIKTIKTSGZ" magic (JS: TSGZ -> gunzip).
        tsgz = content.find(b"TIKTIKTSGZ")
        if tsgz != -1:
            try:
                ts = gzip.decompress(content[tsgz + len(b"TIKTIKTSGZ"):])
            except Exception:
                ts = None
            if ts is not None and len(ts) > 188 and ts[0] == 0x47 and ts[188] == 0x47:
                return ts

        # Generic fallback (JS: first 0x47 with more sync bytes at +188).
        offset = HLSProxyCoreMixin._ts_payload_offset(content)
        if offset is not None:
            ts = HLSProxyCoreMixin._extract_ts_blocks(content, offset)
            if len(ts) > 188 * 4:
                return ts
        return None

    @staticmethod
    def _strip_fake_png_header_from_ts(content: bytes) -> bytes:
        """
        Some providers prepend a fake PNG payload to TS segments.
        embed.st/strmd.st wraps segments as a minimal valid PNG (IHDR+IDAT+IEND,
        ~70 bytes) followed by the raw MPEG-TS stream. ExoPlayer scans for the
        TS sync byte and tolerates this; stricter players (MPV/hls.js used by
        Stremio PC) do not, and stall forever.

        daddyliveplayer.st goes further and hides TS inside the WebP/PNG image
        itself, so try the full image unwrap first.

        We locate the first 0x47 sync byte that is followed by another 0x47 at
        +188 bytes (the TS packet size), then strip everything before it. If no
        such pattern is found we fall back to the legacy 8-byte PNG signature
        strip so we don't regress providers that only prepend 8 bytes.
        """
        if not content:
            return content

        is_gif = content[:6] in (b"GIF87a", b"GIF89a")
        is_image = HLSProxyCoreMixin._is_image_magic(content)
        if is_image:
            unwrapped = HLSProxyCoreMixin._unwrap_image_ts_payload(content)
            if unwrapped is not None:
                logger.debug(
                    "🔓 Unwrapped TS payload from image segment (%d -> %d bytes)",
                    len(content), len(unwrapped),
                )
                return unwrapped

        # Fast path: not a PNG/WebP/GIF wrapper -> nothing to do.
        # GIF89a starts with 0x47 ('G'): never fall into the raw 0x47 sync scan.
        if not is_image or is_gif:
            return content

        # Generic path: scan for the first TS sync byte (0x47) that repeats at
        # +188. Bound the scan so we never iterate over a huge payload.
        scan_limit = min(4096, len(content) - 188)
        for i in range(0, scan_limit):
            if content[i] == 0x47 and content[i + 188] == 0x47:
                if i == 0:
                    return content  # already a clean TS
                payload = content[i:]
                # Sanity-check a few more packet boundaries to avoid false positives.
                if len(payload) > 376 and payload[376] != 0x47:
                    continue
                logger.info(
                    "Removed fake PNG header from TS segment (%d -> %d bytes, header=%d)",
                    len(content), len(payload), i,
                )
                return payload

        # Legacy fallback: strip only the 8-byte PNG signature when the bytes
        # right after it look like a TS packet.
        if len(content) > 8:
            ts_payload = content[8:]
            if ts_payload and ts_payload[0] == 0x47:
                if len(ts_payload) <= 188 or ts_payload[188] == 0x47:
                    logger.info(
                        "Removed fake PNG header from TS segment (%d -> %d bytes)",
                        len(content), len(ts_payload),
                    )
                    return ts_payload

        return content

    async def _compute_key_headers(
        self, key_url: str, secret_key: str, user_agent: str = None
    ) -> tuple[int, int, str, str] | None:
        """
        Compute X-Key-Timestamp, X-Key-Nonce, X-Fingerprint, and X-Key-Path for a /key/ URL.

        Algorithm:
        1. Extract resource and number from URL pattern /key/{resource}/{number}
        2. ts = Unix timestamp in seconds
        3. hmac_hash = HMAC-SHA256(resource, secret_key).hex()
        4. nonce = proof-of-work: find i where MD5(hmac+resource+number+ts+i)[:4] < 0x1000
        5. fingerprint = SHA256(useragent + screen_resolution + timezone + language).hex()[:16]
        6. key_path = HMAC-SHA256("resource|number|ts|fingerprint", secret_key).hex()[:16]

        Args:
            key_url: The key URL containing /key/{resource}/{number}
            secret_key: The HMAC secret key
            user_agent: The user agent string for fingerprint calculation

        Returns:
            Tuple of (timestamp, nonce, fingerprint, key_path) or None if URL doesn't match pattern
        """
        # Extract resource and number from URL
        pattern = r"/key/([^/]+)/(\d+)"
        match = re.search(pattern, key_url)

        if not match:
            return None

        resource = match.group(1)
        number = match.group(2)

        ts = int(time.time())

        # Compute HMAC-SHA256
        hmac_hash = hmac.new(
            secret_key.encode("utf-8"), resource.encode("utf-8"), hashlib.sha256
        ).hexdigest()

        # Proof-of-work loop (CPU-bound, run in thread pool to not block event loop)
        loop = asyncio.get_event_loop()
        nonce = await loop.run_in_executor(None, HLSProxyCoreMixin._pow_search, hmac_hash, resource, number, ts, 50000)

        # Compute fingerprint
        fp_user_agent = (
            user_agent
            if user_agent
            else "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
        )
        fp_screen_res = "1920x1080"
        fp_timezone = "UTC"
        fp_language = "en"

        fp_string = f"{fp_user_agent}{fp_screen_res}{fp_timezone}{fp_language}"

        fingerprint = hashlib.sha256(fp_string.encode("utf-8")).hexdigest()[:16]

        # Compute key-path
        key_path_string = f"{resource}|{number}|{ts}|{fingerprint}"
        key_path = hmac.new(
            secret_key.encode("utf-8"), key_path_string.encode("utf-8"), hashlib.sha256
        ).hexdigest()[:16]

        return ts, nonce, fingerprint, key_path

    async def _get_session(self, prefer_default_family: bool = False, url: str = None):
        if url:
            await self._check_dynamic_warp_bypass(url)
        target_attr = "flex_session" if prefer_default_family else "session"
        session = getattr(self, target_attr)
        if session is None or session.closed:
            connector_kwargs = {
                "limit": 0,
                "limit_per_host": 0,
                "keepalive_timeout": 15,
                "enable_cleanup_closed": True,
                "use_dns_cache": True,
            }
            # The known-good MPD path used IPv4 for DIRECT connections.
            # Keep WARP/proxy routes dual-stack; this only avoids broken VPS
            # IPv6 paths for direct CDN requests.
            if not prefer_default_family:
                connector_kwargs["family"] = socket.AF_INET
            connector = TCPConnector(**connector_kwargs)
            session = aiohttp.ClientSession(
                timeout=ClientTimeout(total=None, connect=30, sock_connect=30, sock_read=30),
                connector=connector,
            )
            setattr(self, target_attr, session)
        self._session_atime = time.time()
        return session

    async def _check_dynamic_warp_bypass(self, url: str):
        """Dynamically adds domain to WARP bypass if it matches known patterns."""
        _ENABLE_WARP = _shared.ENABLE_WARP
        if not _ENABLE_WARP:
            return

        try:
            from urllib.parse import urlsplit
            domain = urlsplit(url).netloc
            if not domain: return

            # Sanitize domain: only allow valid hostname characters
            if not re.match(r'^[a-zA-Z0-9.\-*]+$', domain):
                return

            if is_dynamic_warp_bypass_candidate(domain):
                if domain not in BYPASSED_WARP_DOMAINS:
                    base_domain = ".".join(domain.split(".")[-2:])
                    logging.info(f"⚠️ [Dynamic Bypass] Adding {base_domain} (and {domain}) to the EasyProxy WARP exclusion list...")

                    _WARP_EXCLUDE_DOMAINS = _shared.WARP_EXCLUDE_DOMAINS
                    if isinstance(_WARP_EXCLUDE_DOMAINS, list):
                        if base_domain not in _WARP_EXCLUDE_DOMAINS:
                            _WARP_EXCLUDE_DOMAINS.append(base_domain)
                        if domain not in _WARP_EXCLUDE_DOMAINS:
                            _WARP_EXCLUDE_DOMAINS.append(domain)

                    BYPASSED_WARP_DOMAINS.add(domain)
                    BYPASSED_WARP_DOMAINS.add(base_domain)
        except Exception as e:
            logging.error(f"❌ Error in dynamic WARP bypass: {e}")

    async def _get_proxy_session(
        self,
        url: str,
        bypass_warp: bool = False,
        forced_proxy: str | None = None,
        session_key: str | None = None,
        force_direct: bool = False,
    ):
        """Create a fresh session or reuse an existing one for the given URL.

        Returns: (session, proxy_url) tuple
        - session: The aiohttp ClientSession (wrapped) to use
        - proxy_url: The proxy URL being used, or None for direct connection
        """
        await self._check_dynamic_warp_bypass(url)

        if forced_proxy:
            forced_proxy = urllib.parse.unquote(forced_proxy)
            forced_proxy = _config.resolve_proxy_alias(forced_proxy)
            if forced_proxy.lower() == "off":
                forced_proxy = None

        # proxy=off disables configured/forced proxies. Keep a forced proxy
        # active when only WARP is bypassed: proxies command over WARP.
        if _shared.BYPASS_PROXIES_CONTEXT.get():
            forced_proxy = None

        # A generated manifest/segment URL can outlive an admin toggle and
        # still carry the old WARP proxy in its query string. WARP=off or the
        # admin WARP switch must invalidate that stale route before selecting
        # a connector; otherwise direct mode still tries 127.0.0.1:1080.
        if forced_proxy and _config.is_warp_proxy_url(forced_proxy) and (
            bypass_warp or not _config._get_dynamic_warp_enabled()
        ):
            logger.debug(
                "Ignoring stale WARP route %s (WARP bypassed/disabled)",
                forced_proxy,
            )
            forced_proxy = None

        # ponytail: proxy_exclude_domains drops even explicit ?proxy= (WARP exempt)
        forced_proxy = _config.effective_forced_proxy(url, forced_proxy)

        # Stale proxy sessions cleanup (>60s idle, aligned with connector
        # keepalive_timeout). The WARP session stays pooled; reusable upstream
        # sockets avoid rebuilding SOCKS+TLS for every media request.
        if hasattr(self, "_proxy_session_atimes"):
            now = time.time()
            _warp_url = _shared.WARP_PROXY_URL
            stale = [p for p, t in self._proxy_session_atimes.items() if now - t > 60 and p != _warp_url]
            for p_url in stale:
                p_sess = self._proxy_sessions.pop(p_url, None)
                self._proxy_session_atimes.pop(p_url, None)
                if p_sess and not p_sess.closed:
                    retire_session(self, p_sess)

        proxy = None if force_direct else (forced_proxy or get_proxy_for_url(url, bypass_warp=bypass_warp))
        # A host explicitly excluded from WARP with no proxy left in the chain has
        # only one route: direct. Without this, warp_exclude_domains + proxy=off is
        # a dead end ("No proxy route available") instead of the split routing it
        # declares (e.g. daddy hosts via WARP, TikTok CDN direct, whose WARP egress
        # is banned while the server IP is clean). Untouched otherwise.
        direct_ok = _config.is_direct_connection_allowed(bypass_warp) or (
            not proxy and _config._is_warp_excluded(url or "")
        )
        if not proxy and not force_direct and not direct_ok:
            raise aiohttp.ClientConnectionError(
                "No proxy route available; direct fallback disabled"
            )
        if proxy == _shared.WARP_PROXY_URL:
            # Refresh on every real request, not only when the pooled session
            # is created; this prevents recycling during an active HLS stream.
            _config.WARP_LAST_ACTIVITY = time.monotonic()

        prefer_default_family = prefer_default_family_for_url(url)

        if proxy:
            if not hasattr(self, "_proxy_sessions"):
                self._proxy_sessions = {}
                self._proxy_session_atimes = {}

            # Media requests get an isolated pool for every playback, no
            # matter whether route is WARP, another proxy, or direct.
            use_stream_pool = bool(session_key)
            if use_stream_pool:
                if not hasattr(self, "_stream_proxy_sessions"):
                    self._stream_proxy_sessions = {}
                    self._stream_proxy_session_atimes = {}
                stream_key = (proxy, str(session_key))
                stream_session = self._stream_proxy_sessions.get(stream_key)
                if stream_session is None or stream_session.closed:
                    logger.info(
                        "[NET] Creating per-stream proxy session: %s",
                        str(session_key)[:32],
                    )
                    connector = get_connector_for_proxy(
                        proxy,
                        limit=0,
                        limit_per_host=0,
                        keepalive_timeout=60,
                        enable_cleanup_closed=True,
                    )
                    timeout = ClientTimeout(
                        total=None,
                        connect=30,
                        sock_connect=30,
                        sock_read=30,
                    )
                    stream_session = ClientSession(
                        timeout=timeout,
                        connector=connector,
                        read_bufsize=1024 * 1024,
                    )
                    self._stream_proxy_sessions[stream_key] = stream_session
                self._stream_proxy_session_atimes[stream_key] = time.time()
                return SharedSessionWrapper(stream_session), proxy

            # Evict oldest session if cache gets too large (e.g. >= 10) to prevent memory leak
            if len(self._proxy_sessions) >= 10 and proxy not in self._proxy_sessions:
                try:
                    _warp_url = _shared.WARP_PROXY_URL
                    candidates = [p for p in self._proxy_sessions if p != _warp_url]
                    if candidates:
                        oldest_proxy = min(candidates, key=lambda p: self._proxy_session_atimes.get(p, 0))
                        oldest_sess = self._proxy_sessions.pop(oldest_proxy, None)
                        self._proxy_session_atimes.pop(oldest_proxy, None)
                        if oldest_sess and not oldest_sess.closed:
                            retire_session(self, oldest_sess)
                            logger.info(f"[NET] Evicted oldest proxy session: {oldest_proxy}")
                except Exception as e:
                    logger.warning(f"Failed to evict proxy session: {e}")

            if proxy not in self._proxy_sessions or self._proxy_sessions[proxy].closed:
                logger.info(f"[NET] Creating pooled proxy session: {proxy}")
                try:
                    connector_kwargs = {
                        "limit": 0,
                        "limit_per_host": 0,
                    }
                    if _shared.WARP_PROXY_URL and proxy == _shared.WARP_PROXY_URL:
                        # Reuse short-lived upstream connections during HLS
                        # playback. Network failures invalidate this pooled
                        # session and trigger a fresh WARP connection.
                        connector_kwargs["keepalive_timeout"] = 15
                        connector_kwargs["enable_cleanup_closed"] = True
                    else:
                        connector_kwargs["keepalive_timeout"] = 15
                    connector = get_connector_for_proxy(proxy, **connector_kwargs)
                    timeout = ClientTimeout(total=None, connect=30, sock_connect=30, sock_read=30)
                    session = ClientSession(timeout=timeout, connector=connector)
                    self._proxy_sessions[proxy] = session
                except Exception as e:
                    logger.warning(f"Failed to create proxy connector: {e}")
                    raise
            else:
                session = self._proxy_sessions[proxy]

            self._proxy_session_atimes[proxy] = time.time()
            return SharedSessionWrapper(session), proxy

        if session_key:
            if not hasattr(self, "_stream_proxy_sessions"):
                self._stream_proxy_sessions = {}
                self._stream_proxy_session_atimes = {}
            stream_key = (None, str(session_key), prefer_default_family)
            stream_session = self._stream_proxy_sessions.get(stream_key)
            if stream_session is None or stream_session.closed:
                logger.info(
                    "[NET] Creating per-stream direct session: %s",
                    str(session_key)[:32],
                )
                connector_kwargs = {
                    "limit": 0,
                    "limit_per_host": 0,
                    "keepalive_timeout": 60,
                    "enable_cleanup_closed": True,
                    "use_dns_cache": True,
                }
                if not prefer_default_family:
                    connector_kwargs["family"] = socket.AF_INET
                connector = TCPConnector(**connector_kwargs)
                stream_session = ClientSession(
                    timeout=ClientTimeout(
                        total=None,
                        connect=30,
                        sock_connect=30,
                        sock_read=30,
                    ),
                    connector=connector,
                    read_bufsize=1024 * 1024,
                )
                self._stream_proxy_sessions[stream_key] = stream_session
            self._stream_proxy_session_atimes[stream_key] = time.time()
            return SharedSessionWrapper(stream_session), None

        session = await self._get_session(prefer_default_family=prefer_default_family)
        return SharedSessionWrapper(session), None

    async def _recover_tunnel_proxy(self, proxy_url: str | None) -> bool:
        """Reconnect the local WireGuard tunnel behind proxy_url and refresh sessions.

        Returns True only when the tunnel was actually restarted and its SOCKS
        bind is ready, so callers can retry the failed request.
        """
        slot = wg_tunnels.slot_for_proxy_url(proxy_url)
        if not slot or not await wg_tunnels.reconnect(slot):
            return False
        _config.clear_proxy_dead(proxy_url)
        await self._invalidate_proxy_session(proxy_url, invalidate_streams=True)
        logger.warning("[NET] Recovered WireGuard tunnel %s for %s", slot, proxy_url)
        return True

    async def _invalidate_proxy_session(
        self,
        proxy_url: str | None,
        session_key: str | None = None,
        invalidate_streams: bool = False,
    ) -> bool:
        """Drop one pooled proxy session so the next request gets a new connector."""
        if not proxy_url:
            return False

        invalidated = False
        stream_sessions = getattr(self, "_stream_proxy_sessions", None)
        stream_atimes = getattr(self, "_stream_proxy_session_atimes", None)
        if (
            stream_sessions is not None
            and stream_atimes is not None
            and (session_key is not None or invalidate_streams)
        ):
            stream_keys = [
                key for key in stream_sessions
                if key[0] == proxy_url
                and (
                    invalidate_streams
                    or key[1] == str(session_key)
                )
            ]
            for key in stream_keys:
                session = stream_sessions.pop(key, None)
                stream_atimes.pop(key, None)
                if session and not session.closed:
                    retire_session(self, session)
                invalidated = True

        # A stream-scoped WARP session must not invalidate the shared WARP
        # session used by other requests/streams.
        if session_key is not None and proxy_url == _shared.WARP_PROXY_URL:
            if invalidated:
                logger.warning("[NET] Invalidated stream proxy session: %s", proxy_url)
            return invalidated

        if not hasattr(self, "_proxy_sessions"):
            if invalidated:
                logger.warning("[NET] Invalidated stream proxy session: %s", proxy_url)
            return invalidated
        session = self._proxy_sessions.pop(proxy_url, None)
        if hasattr(self, "_proxy_session_atimes"):
            self._proxy_session_atimes.pop(proxy_url, None)
        if not session:
            if invalidated:
                logger.warning("[NET] Invalidated stream proxy session: %s", proxy_url)
            return invalidated
        if not session.closed:
            retire_session(self, session)
        logger.warning("[NET] Invalidated pooled proxy session: %s", proxy_url)
        return True

    async def _invalidate_direct_session(
        self,
        url: str | None = None,
        session_key: str | None = None,
    ) -> bool:
        """Detach a stale shared DIRECT connector without changing routing policy."""
        prefer_default_family = prefer_default_family_for_url(url or "")
        if session_key is not None:
            stream_sessions = getattr(self, "_stream_proxy_sessions", None)
            stream_atimes = getattr(self, "_stream_proxy_session_atimes", None)
            if stream_sessions is not None and stream_atimes is not None:
                key = (None, str(session_key), prefer_default_family)
                session = stream_sessions.pop(key, None)
                stream_atimes.pop(key, None)
                if session and not session.closed:
                    retire_session(self, session)
                if session:
                    logger.warning("[NET] Invalidated stream DIRECT session: %s", key[1])
                return bool(session)
        attr = "flex_session" if prefer_default_family else "session"
        session = getattr(self, attr, None)
        if session is None or session.closed:
            setattr(self, attr, None)
            return False

        setattr(self, attr, None)
        retire_session(self, session)
        logger.warning("[NET] Invalidated pooled DIRECT session: %s", attr)
        return True

    async def _retry_special_cdn_request(self, request_target, headers, disable_ssl: bool):
        """Retry a provider-protected CDN once via an alternate aiohttp route."""
        _ENABLE_WARP = _shared.ENABLE_WARP
        _WARP_PROXY_URL = _shared.WARP_PROXY_URL
        _GLOBAL_PROXIES = _shared.GLOBAL_PROXIES
        retry_proxy = None
        if _ENABLE_WARP and _WARP_PROXY_URL and "127.0.0.1" not in _WARP_PROXY_URL:
            retry_proxy = _WARP_PROXY_URL
        elif _ENABLE_WARP and _WARP_PROXY_URL:
            from config import is_proxy_alive_async
            if await is_proxy_alive_async(_WARP_PROXY_URL):
                retry_proxy = _WARP_PROXY_URL
        elif _GLOBAL_PROXIES:
            retry_proxy = _GLOBAL_PROXIES[0]

        if not retry_proxy:
            return None

        try:
            connector = get_connector_for_proxy(
                retry_proxy,
                limit=0,
                limit_per_host=0,
                keepalive_timeout=15,
                rdns=True,
            )
            timeout = ClientTimeout(total=None, connect=30, sock_connect=30, sock_read=None)
            async with ClientSession(timeout=timeout, connector=connector) as retry_session:
                async with retry_session.get(
                    request_target,
                    headers=headers,
                    ssl=not disable_ssl,
                ) as retry_resp:
                    if retry_resp.status not in [200, 206]:
                        return None
                    return {
                        "status": retry_resp.status,
                        "headers": dict(retry_resp.headers),
                        "body": await retry_resp.read(),
                        "proxy": retry_proxy,
                    }
        except Exception as e:
            logger.warning("Provider CDN retry via alternate route failed: %r", e)
            return None

    @staticmethod
    def _query_flag_is_true(value: str | None) -> bool:
        if value is None:
            return False
        return str(value).strip().lower() in {"1", "true", "yes", "on"}

    def _should_force_direct_from_query(self, request) -> bool:
        direct_param = request.query.get("direct")
        if self._query_flag_is_true(direct_param):
            return True

        for param_name, param_value in request.query.items():
            if not param_name.startswith("h_"):
                continue
            header_name = param_name[2:].replace("_", "-").lower()
            if header_name in {"x-direct-connection", "x-force-direct"}:
                return self._query_flag_is_true(param_value)

        return False

    async def get_extractor(self, url: str, request_headers: dict, host: str = None, bypass_warp: bool = False):
        """Ottiene l'estrattore appropriato per l'URL."""
        result = await resolve_extractor(
            self,
            url,
            request_headers,
            host=host,
            bypass_warp=bypass_warp,
        )
        if result:
            for ek, ev in self.extractors.items():
                if ev is result:
                    self._extractor_atimes[ek] = time.time()
                    break
        return result

    def _extractor_key_for_instance(self, extractor) -> str | None:
        for key, cached_extractor in self.extractors.items():
            if cached_extractor is extractor:
                return key
        if extractor is not None:
            name = getattr(extractor, "extractor_name", None)
            if name:
                return name
        return None

    @asynccontextmanager
    async def hold_extractor(self, extractor):
        """Use an already-resolved extractor; retire it when the last
        concurrent user leaves, even if the block raises."""
        inflight = getattr(self, "_extractor_inflight", None)
        if inflight is None:
            inflight = self._extractor_inflight = {}
        key = id(extractor)
        inflight[key] = inflight.get(key, 0) + 1
        try:
            yield extractor
        finally:
            remaining = inflight.get(key, 1) - 1
            if remaining > 0:
                inflight[key] = remaining
            else:
                inflight.pop(key, None)
                HLSProxyCoreMixin._retire_extractors(self, [extractor])

    @asynccontextmanager
    async def borrow_extractor(self, url, request_headers, host=None, bypass_warp=False):
        """Look up an extractor and retire it when the block exits: it only
        lives for the operation that borrowed it."""
        extractor = await self.get_extractor(
            url, request_headers, host=host, bypass_warp=bypass_warp
        )
        async with HLSProxyCoreMixin.hold_extractor(self, extractor):
            yield extractor

    async def _close_extractor_now(self, extractor):
        """Drop and close an extractor immediately (failed extraction)."""
        if extractor is None:
            return
        for key, value in list(self.extractors.items()):
            if value is extractor:
                self.extractors.pop(key, None)
                getattr(self, "_extractor_atimes", {}).pop(key, None)
        close = getattr(extractor, "close", None)
        if close:
            try:
                await close()
            except Exception:
                pass

    def _retire_extractors(self, extractors):
        """Detach extractor instances from the cache and drain their sessions:
        close immediately when no request is in flight, with the cleanup loop
        as backstop. New requests build fresh instances."""
        retired = getattr(self, "_retired_extractors", None)
        if retired is None:
            retired = self._retired_extractors = []
        atimes = getattr(self, "_retired_extractor_atimes", None)
        if atimes is None:
            atimes = self._retired_extractor_atimes = {}
        inflight = getattr(self, "_extractor_inflight", None) or {}
        now = time.time()
        for extractor in extractors:
            if extractor is None or id(extractor) in atimes or inflight.get(id(extractor)):
                continue
            for key in [k for k, e in self.extractors.items() if e is extractor]:
                self.extractors.pop(key, None)
                self._extractor_atimes.pop(key, None)
            retired.append(extractor)
            atimes[id(extractor)] = now
            # Close the sessions as soon as they have no in-flight request
            # (retire_session drains first). Step 3b is the hard backstop.
            sessions = {getattr(extractor, "session", None), *getattr(extractor, "_route_sessions", {}).values()}
            for session in sessions:
                # grace=0: the extractor is already out of the cache, so no new
                # borrower can reach this session; in-flight requests are still
                # honoured by the drain check.
                retire_session(self, session, grace=0)

    def _invalidate_extractors(self):
        """Retire active extractors so in-flight requests can finish, while
        new requests get fresh instances with updated routing/proxies."""
        HLSProxyCoreMixin._retire_extractors(self, list(self.extractors.values()))

    @staticmethod
    def _stream_key_for_url(url: str | None) -> str | None:
        if not url:
            return None
        return hashlib.md5(url.encode()).hexdigest()[:12]

    def _request_forces_max_res(self, request, extractor_key: str | None, source: str) -> bool:
        """Apply the max-res policy for this request.

        Direct /proxy/mpd and /proxy/hls calls honour the admin MPD/HLS
        switches; requests that belong to an extractor (query namespace or the
        extractor endpoint itself) honour only the per-extractor list.
        """
        query_key = request.query.get("extractor_key", "")
        proxy_endpoint = request.path.startswith("/proxy/")
        key = query_key or ("" if proxy_endpoint else (extractor_key or ""))
        requested = request.query.get("max_res", "").lower() in {"1", "true", "yes", "on"}
        return _config.should_force_max_res(
            key,
            requested,
            source,
            proxy_endpoint=proxy_endpoint,
        )

    def _reuse_stream_key(self, source_key: str, client_id: str = "") -> str:
        """Keep one playback namespace while the player polls the extractor.

        Players reload the extractor URL every few seconds; minting a new
        stream_key per call created (and closed) one upstream session per poll.
        Reuse the key per source+client IP for a quiet period (60s, the same
        idle TTL the session reaper uses), so viewers behind different IPs keep
        separate sessions while devices that share an IP also share the session.
        """
        now = time.time()
        cache = getattr(self, "_stream_key_cache", None)
        if cache is None:
            cache = {}
            self._stream_key_cache = cache
        cache_key = f"{client_id}|{source_key}"
        entry = cache.get(cache_key)
        if entry and now - entry[0] < self.STREAM_KEY_REUSE_SECONDS:
            cache[cache_key] = (now, entry[1])
            return entry[1]
        stream_key = f"{source_key}-{secrets.token_hex(6)}"
        cache[cache_key] = (now, stream_key)
        while len(cache) > 512:
            oldest = min(cache, key=lambda key: cache[key][0])
            cache.pop(oldest, None)
        return stream_key

    def _mark_proxy_dead_if_allowed(self, proxy_url: str | None, dead_duration: int = 300, extractor_key: str | None = None):
        if not proxy_url:
            return
        normalized_key = (extractor_key or "").replace("_direct", "").replace("_noproxy", "")
        extractor_proxies = get_extractor_proxies(normalized_key)
        if len(extractor_proxies) == 1 and urllib.parse.unquote(proxy_url) == urllib.parse.unquote(extractor_proxies[0]):
            logger.info(
                "Proxy %s failed for extractor %s, but it is the only configured extractor proxy; keeping it alive.",
                proxy_url,
                normalized_key or extractor_key,
            )
            return
        mark_proxy_dead(proxy_url, dead_duration=dead_duration)

    async def _resolve_url_id(self, url_id: str) -> str | None:
        """Risolve un url_id nell'URL originale (solo U_ base64 short URLs)."""
        if not url_id:
            return None
        # U_ IDs are base64-encoded URLs
        if url_id.startswith("u_"):
            try:
                encoded = url_id[2:]
                padding = 4 - len(encoded) % 4
                if padding != 4:
                    encoded += "=" * padding
                return base64.urlsafe_b64decode(encoded).decode()
            except Exception:
                return None
        return None

    async def cleanup(self):
        """Pulizia delle risorse"""
        tasks = list(self._background_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._background_tasks.clear()
        retired = list(getattr(self, "_retired_session_tasks", ()))
        for task in retired:
            task.cancel()
        if retired:
            await asyncio.gather(*retired, return_exceptions=True)
        refresh_tasks = list(getattr(self, "_cdn_refresh_tasks", {}).values())
        for task in refresh_tasks:
            task.cancel()
        if refresh_tasks:
            await asyncio.gather(*refresh_tasks, return_exceptions=True)
        if hasattr(self, "_cdn_refresh_tasks"):
            self._cdn_refresh_tasks.clear()

        try:
            if self.session and not self.session.closed:
                await self.session.close()
            if self.flex_session and not self.flex_session.closed:
                await self.flex_session.close()

            if hasattr(self, "_proxy_sessions"):
                for p_sess in list(self._proxy_sessions.values()):
                    if not p_sess.closed:
                        await p_sess.close()
                self._proxy_sessions.clear()
                if hasattr(self, "_proxy_session_atimes"):
                    self._proxy_session_atimes.clear()

            if hasattr(self, "_stream_proxy_sessions"):
                for p_sess in list(self._stream_proxy_sessions.values()):
                    if not p_sess.closed:
                        await p_sess.close()
                self._stream_proxy_sessions.clear()
                if hasattr(self, "_stream_proxy_session_atimes"):
                    self._stream_proxy_session_atimes.clear()

            for extractor in list(self.extractors.values()):
                if hasattr(extractor, "close"):
                    await extractor.close()
            self.extractors.clear()
            if hasattr(self, "_extractor_atimes"):
                self._extractor_atimes.clear()

            retired = list(getattr(self, "_retired_extractors", ()))
            for extractor in retired:
                if hasattr(extractor, "close"):
                    await extractor.close()
            if hasattr(self, "_retired_extractors"):
                self._retired_extractors.clear()
            if hasattr(self, "_retired_extractor_atimes"):
                self._retired_extractor_atimes.clear()

            await close_socks_bridges()
        except Exception as e:
            logger.error(f"Error during cleanup: {e}")
