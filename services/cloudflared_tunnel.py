"""Managed Cloudflare Tunnel (Quick Tunnel & Named Tunnel) for EasyProxy."""

from __future__ import annotations

import asyncio
from collections import deque
import hashlib
import logging
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import urlparse

import aiohttp

import config as _config
import config_store

logger = logging.getLogger(__name__)

CLOUDFLARED_RELEASE_API_URL = (
    "https://api.github.com/repos/cloudflare/cloudflared/releases/latest"
)
TUNNEL_DIR = Path(config_store.CONFIG_DIR) / "cloudflared"
MANAGED_BIN_DIR = TUNNEL_DIR / "bin"
LOG_PATH = TUNNEL_DIR / "cloudflared.log"

START_TIMEOUT_SECONDS = 35.0
STOP_TIMEOUT_SECONDS = 5.0
MAX_DOWNLOAD_BYTES = 150 * 1024 * 1024
MAX_LOG_LINES = 200

VALID_MODES = ("quick", "named")
VALID_PROTOCOLS = ("http2", "quic", "auto")

_TRYCLOUDFLARE_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com\b", re.IGNORECASE)
_NAMED_READY_RES = (
    re.compile(r"Registered tunnel connection", re.IGNORECASE),
    re.compile(r"Connection [0-9a-f-]+ registered", re.IGNORECASE),
)
_CONFIG_HOSTNAME_RE = re.compile(r"^-?\s*hostname:\s*[\"']?([^\"'#\s]+)", re.IGNORECASE)
_LOG_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\S+\s+(?:INF|WRN|ERR)\s+", re.IGNORECASE)
_ERROR_LINE_RE = re.compile(r"(?:\berror\b|\bfailed\b|\btls:\b|\bx509\b|\bcertificate\b)", re.IGNORECASE)
_NON_ACTIONABLE_RE = (
    re.compile(r"failed to sufficiently increase receive buffer size", re.IGNORECASE),
)

_lock = asyncio.Lock()
_process: asyncio.subprocess.Process | None = None
_reader_tasks: list[asyncio.Task] = []
_stopped_manually: bool = False
_recent_logs: deque[str] = deque(maxlen=MAX_LOG_LINES)
_state: dict[str, object] = {
    "phase": "stopped",
    "mode": "quick",
    "public_url": None,
    "started_at": None,
    "last_error": None,
}


class TunnelError(Exception):
    """Raised for user-facing Cloudflare Tunnel errors."""


def _managed_binary_name() -> str:
    return "cloudflared.exe" if os.name == "nt" else "cloudflared"


def managed_binary_path() -> Path:
    return MANAGED_BIN_DIR / _managed_binary_name()


def resolve_binary() -> tuple[str | None, str | None]:
    """Return (binary_path, source) checking env, PATH, bundled bin/, then managed dir."""
    env_bin = (os.environ.get("CLOUDFLARED_BIN") or "").strip()
    if env_bin and os.path.isfile(env_bin):
        return env_bin, "env"

    found = shutil.which("cloudflared")
    if found:
        return found, "path"

    exe_name = _managed_binary_name()
    bases = []
    if getattr(sys, "frozen", False):
        bases.append(Path(sys.executable).resolve().parent)
        if hasattr(sys, "_MEIPASS"):
            bases.append(Path(sys._MEIPASS))
    else:
        bases.append(Path(__file__).resolve().parent.parent)

    for base in bases:
        for candidate in (base / "bin" / exe_name, base / exe_name):
            if candidate.is_file():
                return str(candidate), "bundled"

    managed = managed_binary_path()
    if managed.is_file():
        return str(managed), "managed"

    return None, None


def platform_asset_spec(system_name: str | None = None, machine: str | None = None) -> tuple[str, str]:
    """Return (release_asset_name, archive_kind) for the current platform."""
    sys_name = (system_name or platform.system()).lower()
    arch = (machine or platform.machine()).lower()

    if arch in ("x86_64", "amd64", "x64"):
        norm_arch = "amd64"
    elif arch in ("aarch64", "arm64"):
        norm_arch = "arm64"
    elif arch in ("i386", "i686", "x86"):
        norm_arch = "386"
    elif arch.startswith("armv7") or arch == "armhf":
        norm_arch = "armhf"
    elif arch.startswith("arm"):
        norm_arch = "arm"
    else:
        raise TunnelError(f"Unsupported architecture for cloudflared: {arch}")

    if sys_name == "windows":
        if norm_arch not in ("amd64", "386"):
            raise TunnelError(f"Unsupported Windows architecture for cloudflared: {norm_arch}")
        return f"cloudflared-windows-{norm_arch}.exe", "none"
    if sys_name == "linux":
        return f"cloudflared-linux-{norm_arch}", "none"
    if sys_name == "darwin":
        if norm_arch not in ("amd64", "arm64"):
            raise TunnelError(f"Unsupported macOS architecture for cloudflared: {norm_arch}")
        return f"cloudflared-darwin-{norm_arch}.tgz", "tgz"

    raise TunnelError(f"Unsupported OS for cloudflared: {sys_name}")


def parse_expected_sha256(release_payload: dict, asset_name: str) -> str | None:
    """Extract sha256 hex digest from GitHub release asset metadata or body."""
    for asset in release_payload.get("assets") or []:
        if asset.get("name") == asset_name:
            digest = str(asset.get("digest") or "").strip().lower()
            if digest.startswith("sha256:"):
                digest = digest[7:]
            if re.fullmatch(r"[a-f0-9]{64}", digest):
                return digest

    body = str(release_payload.get("body") or "")
    pattern = re.compile(rf"^\s*{re.escape(asset_name)}\s*:\s*([a-f0-9]{{64}})\s*$", re.IGNORECASE | re.MULTILINE)
    match = pattern.search(body)
    return match.group(1).lower() if match else None


def verify_sha256(file_path: Path, expected_hex: str) -> None:
    digest = hashlib.sha256()
    with open(file_path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    actual = digest.hexdigest().lower()
    if actual != expected_hex.lower():
        raise TunnelError(
            f"cloudflared SHA256 mismatch (expected {expected_hex[:12]}..., got {actual[:12]}...)"
        )


async def ensure_binary() -> tuple[str, str]:
    """Return an executable cloudflared path, downloading and verifying it if missing."""
    binary, source = resolve_binary()
    if binary and source:
        return binary, source

    asset_name, archive_kind = platform_asset_spec()
    MANAGED_BIN_DIR.mkdir(parents=True, exist_ok=True)
    target = managed_binary_path()
    temp_download = MANAGED_BIN_DIR / f"{asset_name}.tmp.{os.getpid()}"
    temp_binary = MANAGED_BIN_DIR / f"{target.name}.tmp.{os.getpid()}"

    headers = {
        "User-Agent": f"EasyProxy/{_config.APP_VERSION}",
        "Accept": "application/vnd.github+json",
    }
    timeout = aiohttp.ClientTimeout(total=120)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(CLOUDFLARED_RELEASE_API_URL, headers=headers) as resp:
                if resp.status != 200:
                    raise TunnelError(f"Failed to query cloudflared release (HTTP {resp.status})")
                release = await resp.json(content_type=None)

            download_url = None
            for asset in release.get("assets") or []:
                if asset.get("name") == asset_name:
                    download_url = asset.get("browser_download_url")
                    break
            if not download_url:
                raise TunnelError(f"Release asset {asset_name} not found")

            expected_sha = parse_expected_sha256(release, asset_name)
            if not expected_sha:
                raise TunnelError(f"Missing SHA256 checksum for {asset_name}")

            total = 0
            async with session.get(download_url, headers={"User-Agent": headers["User-Agent"]}) as resp:
                if resp.status != 200:
                    raise TunnelError(f"Failed to download {asset_name} (HTTP {resp.status})")
                with open(temp_download, "wb") as handle:
                    while True:
                        chunk = await resp.content.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_DOWNLOAD_BYTES:
                            raise TunnelError("cloudflared download exceeded size limit")
                        handle.write(chunk)

        await asyncio.to_thread(verify_sha256, temp_download, expected_sha)

        if archive_kind == "tgz":
            import tarfile

            def _extract_tgz() -> None:
                with tarfile.open(temp_download, "r:gz") as tar:
                    member = next(
                        (m for m in tar.getmembers() if Path(m.name).name == "cloudflared"),
                        None,
                    )
                    if member is None:
                        raise TunnelError("cloudflared binary missing inside archive")
                    extracted = tar.extractfile(member)
                    if extracted is None:
                        raise TunnelError("Unable to extract cloudflared from archive")
                    with extracted, open(temp_binary, "wb") as out:
                        shutil.copyfileobj(extracted, out)

            await asyncio.to_thread(_extract_tgz)
            temp_download.unlink(missing_ok=True)
            os.replace(temp_binary, target)
        else:
            os.replace(temp_download, target)

        if os.name != "nt":
            os.chmod(target, 0o755)
        logger.info("Downloaded cloudflared (%s) to %s", asset_name, target)
        return str(target), "managed"
    except TunnelError:
        raise
    except Exception as exc:
        raise TunnelError(f"Unable to install cloudflared: {exc}") from exc
    finally:
        temp_download.unlink(missing_ok=True)
        temp_binary.unlink(missing_ok=True)


def normalize_hostname(raw: str | None) -> str | None:
    value = str(raw or "").strip()
    if not value:
        return None
    candidate = value if re.match(r"^https?://", value, re.IGNORECASE) else f"https://{value}"
    parsed = urlparse(candidate)
    if not parsed.hostname or parsed.scheme not in ("http", "https"):
        return None
    netloc = parsed.hostname
    if ":" in netloc and not netloc.startswith("["):
        netloc = f"[{netloc}]"
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    return f"{parsed.scheme}://{netloc}"


def extract_trycloudflare_url(text: str) -> str | None:
    match = _TRYCLOUDFLARE_RE.search(text or "")
    if not match:
        return None
    parsed = urlparse(match.group(0))
    if (parsed.hostname or "").lower() == "api.trycloudflare.com":
        return None
    return match.group(0)


def extract_named_connection_ready(text: str) -> bool:
    return any(pattern.search(text or "") for pattern in _NAMED_READY_RES)


def extract_hostname_from_config(config_path: str) -> str | None:
    try:
        content = Path(config_path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _CONFIG_HOSTNAME_RE.match(line)
        if match:
            return normalize_hostname(match.group(1))
    return None


def extract_error_message(text: str) -> str | None:
    for raw_line in reversed((text or "").splitlines()):
        line = _LOG_PREFIX_RE.sub("", raw_line.strip()).strip()
        if not line:
            continue
        if any(pattern.search(line) for pattern in _NON_ACTIONABLE_RE):
            continue
        if _ERROR_LINE_RE.search(line):
            return line
    return None


def get_tunnel_config() -> dict:
    mode = str(config_store.get("cloudflared_mode", "quick") or "quick").strip().lower()
    if mode not in VALID_MODES:
        mode = "quick"
    protocol = str(config_store.get("cloudflared_protocol", "http2") or "http2").strip().lower()
    if protocol not in VALID_PROTOCOLS:
        protocol = "http2"
    token = str(config_store.get("cloudflared_token", "") or "").strip()
    config_path = str(config_store.get("cloudflared_config_path", "") or "").strip()
    hostname = normalize_hostname(config_store.get("cloudflared_hostname", ""))
    return {
        "mode": mode,
        "protocol": protocol,
        "token": token,
        "config_path": config_path,
        "hostname": hostname or "",
        "auto_start": bool(config_store.get("cloudflared_auto_start", False)),
    }


def save_tunnel_config(payload: dict) -> dict:
    global _stopped_manually
    updates: dict[str, object] = {}
    if "mode" in payload:
        mode = str(payload.get("mode") or "").strip().lower()
        if mode not in VALID_MODES:
            raise TunnelError(f"Invalid mode: {mode!r} (expected 'quick' or 'named')")
        updates["cloudflared_mode"] = mode

    if "protocol" in payload:
        protocol = str(payload.get("protocol") or "").strip().lower()
        if protocol not in VALID_PROTOCOLS:
            raise TunnelError(f"Invalid protocol: {protocol!r} (expected http2, quic, or auto)")
        updates["cloudflared_protocol"] = protocol

    if "token" in payload:
        token = str(payload.get("token") or "").strip()
        if any(ch.isspace() for ch in token):
            raise TunnelError("Named tunnel token cannot contain whitespace")
        updates["cloudflared_token"] = token

    if "config_path" in payload:
        config_path = str(payload.get("config_path") or "").strip()
        if config_path and not os.path.isfile(config_path):
            raise TunnelError(f"Config file not found: {config_path}")
        updates["cloudflared_config_path"] = config_path

    if "hostname" in payload:
        raw_host = str(payload.get("hostname") or "").strip()
        if raw_host:
            norm = normalize_hostname(raw_host)
            if not norm:
                raise TunnelError(f"Invalid hostname/URL: {raw_host!r}")
            updates["cloudflared_hostname"] = norm
        else:
            updates["cloudflared_hostname"] = ""

    if "auto_start" in payload:
        enabled = bool(payload.get("auto_start"))
        updates["cloudflared_auto_start"] = enabled
        if enabled:
            _stopped_manually = False

    if updates:
        config_store.update(updates)
    return get_tunnel_config()


def build_command_and_env(binary: str, cfg: dict, local_port: int) -> tuple[list[str], dict[str, str], str | None]:
    """Build (argv, env, expected_public_url) for Quick or Named tunnel."""
    env = os.environ.copy()
    for proxy_key in (
        "ALL_PROXY", "all_proxy",
        "HTTP_PROXY", "http_proxy",
        "HTTPS_PROXY", "https_proxy",
        "SOCKS_PROXY", "socks_proxy",
    ):
        env.pop(proxy_key, None)

    protocol = cfg["protocol"]
    if protocol != "auto":
        env["TUNNEL_TRANSPORT_PROTOCOL"] = protocol

    target_url = f"http://127.0.0.1:{int(local_port)}"
    if cfg["mode"] == "quick":
        return [binary, "tunnel", "--url", target_url, "--no-autoupdate"], env, None

    # Named tunnel: prefer connector token (passed via env, never argv), else local config.yml.
    token = cfg["token"] or (os.environ.get("CLOUDFLARED_TOKEN") or "").strip()
    config_path = cfg["config_path"] or (os.environ.get("CLOUDFLARED_CONFIG") or "").strip()

    if token:
        # TUNNEL_TOKEN keeps the credential out of process command lines.
        env["TUNNEL_TOKEN"] = token
        public_url = cfg["hostname"] or normalize_hostname(os.environ.get("CLOUDFLARED_HOSTNAME"))
        return [binary, "tunnel", "--no-autoupdate", "run"], env, public_url

    if config_path:
        if not os.path.isfile(config_path):
            raise TunnelError(f"cloudflared config not found: {config_path}")
        public_url = (
            cfg["hostname"]
            or normalize_hostname(os.environ.get("CLOUDFLARED_HOSTNAME"))
            or extract_hostname_from_config(config_path)
        )
        return [binary, "tunnel", "--no-autoupdate", "--config", config_path, "run"], env, public_url

    raise TunnelError("Named Tunnel requires a Tunnel Token or a local config.yml path")


def security_warning() -> str | None:
    if not _config.API_PASSWORD:
        return (
            "API_PASSWORD non configurata: il tunnel esporrà /proxy/*, /extractor/* "
            "e /admin su internet senza password. Imposta API_PASSWORD in .env prima "
            "di condividere l'URL."
        )
    return None


def _append_log(source: str, line: str) -> None:
    ts = time.strftime("%H:%M:%S")
    entry = f"[{ts}] [{source}] {line}"
    _recent_logs.append(entry)
    try:
        TUNNEL_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(entry + "\n")
    except OSError:
        pass


async def _terminate_process(proc: asyncio.subprocess.Process | None) -> None:
    global _reader_tasks
    for task in _reader_tasks:
        task.cancel()
    if _reader_tasks:
        await asyncio.gather(*_reader_tasks, return_exceptions=True)
    _reader_tasks = []

    if proc is None or proc.returncode is not None:
        return
    try:
        proc.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=STOP_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass


def _is_running() -> bool:
    return _process is not None and _process.returncode is None


def status() -> dict:
    binary, source = resolve_binary()
    cfg = get_tunnel_config()
    running = _is_running()
    if not running and _state["phase"] == "running":
        _state["phase"] = "stopped"
        _state["public_url"] = None
        _state["started_at"] = None

    public_url = _state["public_url"] if running else None
    return {
        "running": running,
        "pid": _process.pid if running and _process else None,
        "phase": _state["phase"] if running or _state["phase"] == "error" else "stopped",
        "mode": _state["mode"] if running else cfg["mode"],
        "protocol": cfg["protocol"],
        "public_url": public_url,
        "target_url": f"http://127.0.0.1:{_config.PORT}",
        "binary_installed": bool(binary),
        "binary_source": source,
        "binary_path": binary,
        "token_configured": bool(cfg["token"] or (os.environ.get("CLOUDFLARED_TOKEN") or "").strip()),
        "config_path": cfg["config_path"],
        "hostname": cfg["hostname"],
        "auto_start": cfg["auto_start"],
        "api_password_configured": bool(_config.API_PASSWORD),
        "admin_password_configured": bool(_config.ADMIN_PASSWORD),
        "warning": security_warning(),
        "started_at": _state["started_at"] if running else None,
        "last_error": _state["last_error"],
    }


def logs(lines: int = 100) -> str:
    count = max(1, min(int(lines or 100), MAX_LOG_LINES))
    if _recent_logs:
        return "\n".join(list(_recent_logs)[-count:])
    if LOG_PATH.is_file():
        try:
            content = LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
            return "\n".join(content[-count:])
        except OSError:
            pass
    return ""


async def start() -> dict:
    global _process, _reader_tasks, _stopped_manually
    async with _lock:
        _stopped_manually = False
        if _is_running():
            return status()

        cfg = get_tunnel_config()
        _state.update(phase="starting", mode=cfg["mode"], public_url=None, started_at=None, last_error=None)
        _recent_logs.clear()

        try:
            binary, _ = await ensure_binary()
            argv, env, named_public_url = build_command_and_env(binary, cfg, _config.PORT)
        except Exception as exc:
            _state.update(phase="error", last_error=str(exc))
            raise TunnelError(str(exc)) from exc

        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                creationflags=creationflags,
            )
        except OSError as exc:
            _state.update(phase="error", public_url=None, last_error=str(exc))
            raise TunnelError(f"Failed to launch cloudflared: {exc}") from exc
        _process = proc

        ready_event = asyncio.Event()
        collected_lines: list[str] = []

        async def _pump(stream: asyncio.StreamReader | None, source_name: str) -> None:
            if stream is None:
                return
            while True:
                raw = await stream.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line:
                    continue
                collected_lines.append(line)
                if len(collected_lines) > 200:
                    del collected_lines[:50]
                _append_log(source_name, line)

                if cfg["mode"] == "quick":
                    url = extract_trycloudflare_url(line)
                    if url:
                        _state["public_url"] = url
                        _state["phase"] = "running"
                        _state["started_at"] = time.time()
                        ready_event.set()
                else:
                    if extract_named_connection_ready(line):
                        _state["public_url"] = named_public_url
                        _state["phase"] = "running"
                        _state["started_at"] = time.time()
                        ready_event.set()

        _reader_tasks = [
            asyncio.create_task(_pump(proc.stdout, "stdout")),
            asyncio.create_task(_pump(proc.stderr, "stderr")),
        ]

        async def _wait_exit() -> None:
            await proc.wait()
            ready_event.set()

        wait_exit_task = asyncio.create_task(_wait_exit())
        try:
            await asyncio.wait_for(ready_event.wait(), timeout=START_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            await _terminate_process(proc)
            if _process is proc:
                _process = None
            err = extract_error_message("\n".join(collected_lines)) or "Timed out waiting for Cloudflare Tunnel"
            _state.update(phase="error", public_url=None, last_error=err)
            raise TunnelError(err)
        finally:
            wait_exit_task.cancel()
            await asyncio.gather(wait_exit_task, return_exceptions=True)

        if proc.returncode is not None:
            await _terminate_process(proc)
            if _process is proc:
                _process = None
            err = (
                extract_error_message("\n".join(collected_lines))
                or f"cloudflared exited with code {proc.returncode}"
            )
            _state.update(phase="error", public_url=None, last_error=err)
            raise TunnelError(err)

        logger.info("Cloudflare Tunnel (%s) ready: %s", cfg["mode"], _state["public_url"] or "connected")
        return status()


async def stop(manual: bool = True) -> dict:
    global _process, _stopped_manually
    async with _lock:
        _stopped_manually = manual
        proc = _process
        _process = None
        await _terminate_process(proc)
        _state.update(phase="stopped", public_url=None, started_at=None, last_error=None)
        return status()


async def ensure_running() -> None:
    cfg = get_tunnel_config()
    if not cfg["auto_start"] or _stopped_manually or _is_running():
        return
    try:
        await start()
    except TunnelError as exc:
        logger.warning("Cloudflare Tunnel auto-start failed: %s", exc)


async def keepalive_loop(interval: float = 30.0) -> None:
    while True:
        try:
            await ensure_running()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - never kill the loop
            logger.exception("Cloudflare Tunnel keepalive failed")
        await asyncio.sleep(interval)


__all__ = [
    "TunnelError",
    "build_command_and_env",
    "ensure_binary",
    "ensure_running",
    "extract_error_message",
    "extract_hostname_from_config",
    "extract_named_connection_ready",
    "extract_trycloudflare_url",
    "get_tunnel_config",
    "keepalive_loop",
    "logs",
    "managed_binary_path",
    "normalize_hostname",
    "parse_expected_sha256",
    "platform_asset_spec",
    "resolve_binary",
    "save_tunnel_config",
    "security_warning",
    "start",
    "status",
    "stop",
    "verify_sha256",
]
