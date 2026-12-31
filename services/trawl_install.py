"""Install the official Trawl runtime and its browser natively (Windows, Termux/Linux).

Docker bundles Trawl in the image and never uses this module. Everything lives
in ``<config dir>/trawl``, so it survives EasyProxy updates. Run
``python -m services.trawl_install`` to install from a shell.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import aiohttp

from config_store import CONFIG_DIR

logger = logging.getLogger(__name__)

VERSION = "2.1.0"
_URL = "https://github.com/germondai/trawl/releases/download/v{version}/trawl-runtime-{target}.zip"
_RUNTIMES = {
    ("win32", "amd64"): ("win32-x64", "017f26bf11565d5795f4a2d4dfe9e8bd3e3b65e0482ef3f7ffd4400c247ba963"),
    ("linux", "x86_64"): ("linux-x64", "02bd3ee30c396d84cbf5062b719b284201b163840c6f0088f04fb8df763c12e7"),
    ("linux", "aarch64"): ("linux-arm64", "cdbeb0b0657d094f2fc83500067946db73b0d73b3df26f991cd6a6cb16461475"),
}
_EXECUTABLES = ("trawl-server", "trawl-engine", "trawl-waf", "ffmpeg")

HOME = Path(CONFIG_DIR).resolve() / "trawl"
ENGINE = HOME / f"engine-{VERSION}"
_SERVER = ENGINE / ("trawl-server.exe" if os.name == "nt" else "trawl-server")
# Written last, once the runtime has verified and activated the browser.
_READY = HOME / f"ready-{VERSION}"

_progress = ""


def _target() -> tuple[str, str] | None:
    return _RUNTIMES.get((sys.platform, platform.machine().lower()))


def command() -> list[str] | None:
    """Command line of the installed native server, None until it is ready."""
    if _READY.is_file() and _SERVER.is_file():
        # --watch-parent: exit when stdin closes, so a killed EasyProxy leaves no browser behind.
        return [str(_SERVER), "serve", "--watch-parent", "--home", str(HOME)]
    return None


def status() -> str:
    """Why the native server is not available, for the solver error message."""
    if _progress:
        return f"installazione di Trawl in corso ({_progress}), riprova tra qualche minuto"
    if _target() is None:
        return "Trawl nativo non disponibile su questo sistema: configura TRAWL_URL"
    return "Trawl non installato: esegui 'python -m services.trawl_install' oppure configura TRAWL_URL"


def auto_install_enabled() -> bool:
    """The Windows build installs on first start; Termux does it from its setup script."""
    return (
        os.name == "nt"
        and os.getenv("TRAWL_AUTO_INSTALL", "1").strip().lower() not in {"0", "off", "false", "no"}
        and not os.getenv("TRAWL_URL", "").strip()
        and not os.getenv("TRAWL_COMMAND", "").strip()
    )


def _report(text: str) -> None:
    global _progress
    if text != _progress:
        _progress = text
        if text:
            logger.warning("Trawl: %s", text)


async def _download(url: str, sha256: str, dest: Path) -> None:
    digest = hashlib.sha256()
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as response:
            response.raise_for_status()
            total = response.content_length or 0
            done = 0
            with open(dest, "wb") as output:
                async for chunk in response.content.iter_chunked(1 << 20):
                    output.write(chunk)
                    digest.update(chunk)
                    done += len(chunk)
                    if total:
                        _report(f"motore {done * 10 // total * 10}%")
    if digest.hexdigest() != sha256:
        raise RuntimeError("checksum del motore Trawl non valido")


def _extract(archive: Path, staged: Path) -> None:
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(staged)
    if os.name != "nt":
        # zipfile drops the executable bits.
        for name in _EXECUTABLES:
            (staged / name).chmod(0o755)
    staged.rename(ENGINE)


async def _install_engine() -> None:
    target, sha256 = _target()
    archive = HOME / "engine.zip"
    staged = HOME / "engine.stage"
    shutil.rmtree(staged, ignore_errors=True)
    try:
        await _download(_URL.format(version=VERSION, target=target), sha256, archive)
        await asyncio.to_thread(_extract, archive, staged)
    finally:
        archive.unlink(missing_ok=True)
        shutil.rmtree(staged, ignore_errors=True)


async def _install_browser() -> None:
    """Let the runtime download, verify and activate its own browser (~1.3 GB, resumable)."""
    for attempt in range(1, 5):
        try:
            process = await asyncio.create_subprocess_exec(
                str(_SERVER), "--manage", "--progress", "--watch-parent",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            result = asyncio.create_task(process.stdout.read())
            try:
                request = {"action": "installBrowser", "home": str(HOME), "resume": True}
                # stdin stays open: closing it tells the runtime that its parent is gone.
                process.stdin.write(json.dumps(request).encode() + b"\n")
                await process.stdin.drain()
                async for line in process.stderr:
                    try:
                        step = json.loads(line)
                    except ValueError:
                        continue
                    total = step.get("total")
                    percent = f" {step.get('completed', 0) * 10 // total * 10}%" if total else ""
                    _report(f"browser {step.get('phase')}{percent}")
                output = (await result).decode(errors="replace").strip()
                await process.wait()
            finally:
                result.cancel()
                if process.returncode is None:
                    process.kill()
                    await process.wait()
                await asyncio.gather(result, return_exceptions=True)
            reply = json.loads(output.splitlines()[-1]) if output else {}
            if process.returncode or not reply.get("ok"):
                raise RuntimeError(reply.get("error") or f"installazione browser fallita (exit={process.returncode})")
            return
        except Exception as exc:
            if attempt == 4:
                raise
            _report("")
            logger.warning("Trawl: browser non installato (tentativo %d/4): %s; riprovo tra %ds", attempt, exc, 2 ** attempt)
            await asyncio.sleep(2 ** attempt)


async def install() -> bool:
    """Install whatever is missing. Returns False (and logs why) on failure."""
    if command():
        return True
    if _target() is None:
        logger.warning("Trawl: %s", status())
        return False
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        if not _SERVER.is_file():
            await _install_engine()
        await _install_browser()
        _READY.touch()
        for old in HOME.glob("engine-*"):
            if old != ENGINE:
                shutil.rmtree(old, ignore_errors=True)
        logger.warning("Trawl: installazione completata")
        return True
    except Exception as exc:
        logger.error("Trawl: installazione non riuscita, riprovo al prossimo avvio: %s", exc or repr(exc))
        return False
    finally:
        _report("")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(0 if asyncio.run(install()) else 1)
