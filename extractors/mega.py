"""MEGA public file extractor and crypto helpers."""

import base64
import json
import random
import re
import struct
import urllib.parse

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

from extractors.base import BaseExtractor, ExtractorError

MEGA_API = "https://g.api.mega.co.nz/cs"

_MEGA_HOSTS = {"mega.nz", "www.mega.nz", "mega.co.nz", "www.mega.co.nz"}
_HANDLE_RE = re.compile(r"^[A-Za-z0-9_-]{4,32}$")
_PATH_RE = re.compile(r"^/(?:file|embed)/([A-Za-z0-9_-]+)$", re.IGNORECASE)

MEGA_ERROR_STATUS = {
    -4: 429,
    -17: 429,
    -3: 503,
    -18: 503,
    -9: 404,
    -16: 404,
    -11: 404,
}


class MegaApiError(ExtractorError):
    """MEGA API / CDN failure carrying the HTTP status to return."""

    def __init__(self, message: str, status_code: int = 503, code: int | None = None):
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = code


def _decode_mega_key(key_b64: str) -> bytes:
    raw = str(key_b64 or "").strip()
    if not raw:
        raise ExtractorError("Invalid MEGA key")
    try:
        key = base64.b64decode(
            raw + "=" * (-len(raw) % 4), altchars=b"-_", validate=True
        )
    except Exception:
        raise ExtractorError("Invalid MEGA key")
    if len(key) != 32:
        raise ExtractorError("Invalid MEGA key")
    return key


def parse_mega_link_details(url: str) -> dict:
    """Return handle, key_b64 and optional folder_id for a MEGA file link."""
    raw = str(url or "").strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
    except Exception:
        raise ExtractorError("Invalid MEGA link")
    if (parsed.hostname or "").lower() not in _MEGA_HOSTS:
        raise ExtractorError("Not a MEGA link")
    path = parsed.path or ""
    frag = parsed.fragment or ""
    if "/folder/" in path.lower() or frag[:2].upper() == "F!":
        raise ExtractorError("MEGA folder links are not supported")
    path_match = _PATH_RE.fullmatch(path)
    if path_match:
        handle = path_match.group(1)
        key_b64 = frag
    elif path in {"", "/"} and frag.startswith("!"):
        parts = frag[1:].split("!")
        if len(parts) != 2:
            raise ExtractorError("Invalid MEGA link")
        handle, key_b64 = parts
    else:
        raise ExtractorError("Unsupported MEGA link")
    if not _HANDLE_RE.fullmatch(handle or ""):
        raise ExtractorError("Invalid MEGA file handle")
    n_values = [
        value
        for name, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if name == "n"
    ]
    if len(n_values) > 1:
        raise ExtractorError("Duplicate MEGA folder id")
    folder_id = n_values[0] if n_values else None
    if folder_id is not None and not _HANDLE_RE.fullmatch(folder_id):
        raise ExtractorError("Invalid MEGA folder handle")
    key_b64 = str(key_b64 or "").strip()
    _decode_mega_key(key_b64)
    return {"handle": handle, "key_b64": key_b64, "folder_id": folder_id}


def parse_mega_link(url: str) -> tuple[str, str]:
    """Return (handle, key_b64) for a public MEGA file link."""
    details = parse_mega_link_details(url)
    return details["handle"], details["key_b64"]


def derive_mega_aes(handle_key_b64: str) -> tuple[bytes, int]:
    """Derive the 16-byte AES key and 128-bit CTR counter from the MEGA key."""
    key = _decode_mega_key(handle_key_b64)
    words = struct.unpack(">8I", key)
    aes_key = struct.pack(
        ">4I",
        words[0] ^ words[4],
        words[1] ^ words[5],
        words[2] ^ words[6],
        words[3] ^ words[7],
    )
    counter_base = int.from_bytes(key[16:24] + b"\0" * 8, "big")
    return aes_key, counter_base


def mega_ctr_cipher(aes_key: bytes, counter_base: int, offset: int = 0):
    """AES-CTR cipher aligned to a plaintext byte offset."""
    offset = max(0, int(offset))
    cipher = AES.new(
        aes_key,
        AES.MODE_CTR,
        nonce=b"",
        initial_value=counter_base + offset // 16,
    )
    skip = offset % 16
    if skip:
        cipher.decrypt(b"\0" * skip)
    return cipher


def mega_ctr_decrypt(
    data: bytes, aes_key: bytes, counter_base: int, offset: int = 0
) -> bytes:
    """Decrypt a slice of a MEGA file that starts at absolute byte offset."""
    return mega_ctr_cipher(aes_key, counter_base, offset).decrypt(data)


class RangeNotSatisfiable(Exception):
    pass


def parse_range_header(range_header: str | None, size: int):
    """Return (start, end) inclusive, None without Range, or raise 416 signal."""
    if not range_header:
        return None
    spec = str(range_header).strip()
    if not spec:
        return None
    if not spec.lower().startswith("bytes="):
        raise RangeNotSatisfiable()
    value = spec[6:].strip()
    if not value or "," in value:
        raise RangeNotSatisfiable()
    if "-" not in value:
        raise RangeNotSatisfiable()
    start_s, end_s = value.split("-", 1)
    start_s, end_s = start_s.strip(), end_s.strip()
    if not start_s and not end_s:
        raise RangeNotSatisfiable()
    if not start_s:
        if not end_s.isdigit():
            raise RangeNotSatisfiable()
        suffix = int(end_s)
        if suffix <= 0 or size <= 0:
            raise RangeNotSatisfiable()
        return max(0, size - suffix), size - 1
    if not start_s.isdigit():
        raise RangeNotSatisfiable()
    start = int(start_s)
    if end_s:
        if not end_s.isdigit():
            raise RangeNotSatisfiable()
        end = int(end_s)
        if end < start:
            raise RangeNotSatisfiable()
    else:
        end = None
    if size <= 0 or start >= size:
        raise RangeNotSatisfiable()
    if end is None or end >= size:
        end = size - 1
    return start, end


def decrypt_mega_attributes(at: str | None, aes_key: bytes) -> dict:
    """Decrypt MEGA file attributes (filename etc.) with AES-CBC zero IV."""
    if not at:
        return {}
    try:
        raw = base64.b64decode(str(at) + "=" * (-len(str(at)) % 4))
        plain = AES.new(aes_key, AES.MODE_CBC, b"\0" * 16).decrypt(raw)
        try:
            plain = unpad(plain, 16)
        except Exception:
            plain = plain.rstrip(b"\0")
        text = plain.decode("utf-8", errors="replace")
        if text.startswith("MEGA"):
            text = text[4:]
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def mega_error_status(code: int) -> int:
    return MEGA_ERROR_STATUS.get(int(code), 503)


def mega_error_message(code: int) -> str:
    status = mega_error_status(code)
    if status == 429:
        return "MEGA transfer quota exceeded"
    if status == 404:
        return "MEGA file unavailable"
    return "MEGA temporarily unavailable"


def mega_api_request_body(handle: str, folder_id: str | None = None) -> list[dict]:
    if folder_id:
        return [{"a": "g", "g": 1, "n": handle}]
    return [{"a": "g", "g": 1, "p": handle}]


def mega_api_url(
    handle: str, request_id: int | None = None, folder_id: str | None = None
) -> str:
    rid = random.randint(0, 2**31 - 1) if request_id is None else int(request_id)
    context = folder_id or handle
    return f"{MEGA_API}?id={rid}&n={urllib.parse.quote(str(context), safe='')}"


def mega_api_request(
    handle: str, request_id: int | None = None, folder_id: str | None = None
) -> tuple[str, list[dict]]:
    return (
        mega_api_url(handle, request_id, folder_id=folder_id),
        mega_api_request_body(handle, folder_id=folder_id),
    )


def parse_mega_api_response(payload) -> dict:
    if not isinstance(payload, list) or not payload:
        raise MegaApiError("MEGA API returned an invalid response", 502)
    item = payload[0]
    if isinstance(item, int):
        if item < 0:
            raise MegaApiError(
                mega_error_message(item), mega_error_status(item), code=item
            )
        raise MegaApiError("MEGA API returned an invalid response", 502)
    if not isinstance(item, dict) or not item.get("g"):
        raise MegaApiError("MEGA file unavailable", 404)
    return item


class MegaExtractor(BaseExtractor):
    def __init__(self, request_headers: dict = None, proxies: list = None, bypass_warp: bool = False):
        super().__init__(request_headers or {}, proxies=proxies, extractor_name="mega", bypass_warp=bypass_warp)
        self.mediaflow_endpoint = "mega_proxy"

    async def extract(self, url: str, **kwargs) -> dict:
        self._apply_routing_kwargs(url, kwargs)
        details = parse_mega_link_details(url)
        handle = details["handle"]
        key_b64 = details["key_b64"]
        folder_id = details["folder_id"]
        query = f"?n={folder_id}" if folder_id else ""
        return {
            "destination_url": f"https://mega.nz/file/{handle}{query}#{key_b64}",
            "request_headers": {"User-Agent": self.base_headers["User-Agent"]},
            "mediaflow_endpoint": "mega_proxy",
            **self._routing_result_fields(),
        }
