"""MCM core module: http_api."""

from __future__ import annotations

import atexit
import gzip
import hashlib
import http.client
import json
import os
import socket
import ssl
import struct
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from array import array
from pathlib import Path
from typing import Any

from . import config
from . import ui

def safe_url(url: str) -> str:
    """
    Percent-encode unsafe characters in CDN download paths without decoding
    already-valid percent escapes (preserves `%2F`, `%2B`, `%20`, etc.).
    """
    parts = urllib.parse.urlsplit(url)
    normalized_path = config._INVALID_PCT_RE.sub("%25", parts.path)
    encoded_path = urllib.parse.quote(
        normalized_path,
        safe="/:@!$&'()*+,;=-._~%",
    )
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, encoded_path, parts.query, parts.fragment)
    )


_ORIGINAL_URLOPEN = urllib.request.urlopen
_THREAD_LOCAL = threading.local()
_ALL_CONN_POOLS_LOCK = threading.Lock()
_ALL_CONN_POOLS: list[dict[tuple[str, str, int], http.client.HTTPConnection]] = []
_SSL_CONTEXT_LOCK = threading.Lock()
_SSL_CONTEXT: ssl.SSLContext | None = None
_SENSITIVE_HEADERS = frozenset({"authorization", "x-api-key", "cookie"})


def _get_ssl_context() -> ssl.SSLContext:
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        with _SSL_CONTEXT_LOCK:
            if _SSL_CONTEXT is None:
                _SSL_CONTEXT = ssl.create_default_context()
    return _SSL_CONTEXT
_STALE_CONN_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.CannotSendRequest,
    http.client.ResponseNotReady,
    http.client.BadStatusLine,
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
)


def _get_thread_conn_pool() -> dict[tuple[str, str, int], http.client.HTTPConnection]:
    pool = getattr(_THREAD_LOCAL, "http_pool", None)
    if pool is None:
        pool = {}
        _THREAD_LOCAL.http_pool = pool
        with _ALL_CONN_POOLS_LOCK:
            _ALL_CONN_POOLS.append(pool)
    return pool


def close_keepalive_connections() -> None:
    """Close all pooled HTTP/HTTPS keep-alive connections across worker threads."""
    with _ALL_CONN_POOLS_LOCK:
        pools = list(_ALL_CONN_POOLS)
        _ALL_CONN_POOLS.clear()
    for pool in pools:
        for conn in list(pool.values()):
            try:
                conn.close()
            except OSError:
                pass
        pool.clear()


atexit.register(close_keepalive_connections)


def _should_use_keepalive(url: str) -> bool:
    """Return True when direct thread-local keep-alive pooling is safe to use."""
    if urllib.request.urlopen is not _ORIGINAL_URLOPEN:
        return False
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    if urllib.request.proxy_bypass(parts.hostname):
        return True
    proxies = urllib.request.getproxies()
    if parts.scheme in proxies or "all" in proxies:
        return False
    return True


def _http_json_keepalive(
    url: str,
    method: str,
    data: bytes | None,
    req_headers: dict[str, str],
    timeout: int,
) -> Any:
    """Execute a JSON HTTP/HTTPS request using a thread-local keep-alive connection."""
    pool = _get_thread_conn_pool()
    current_url = url
    current_method = method.upper()
    current_data = data
    current_headers = dict(req_headers)
    current_headers.setdefault("Connection", "keep-alive")
    current_headers.setdefault("Accept-Encoding", "gzip, identity")
    origin_key: tuple[str, str, int] | None = None

    for _hop in range(6):
        parts = urllib.parse.urlsplit(current_url)
        scheme = parts.scheme.lower()
        host = parts.hostname
        if scheme not in ("http", "https") or not host:
            raise RuntimeError(f"Unsupported URL scheme for {current_url}")
        port = parts.port or (443 if scheme == "https" else 80)
        key = (scheme, host, port)
        target = urllib.parse.urlunsplit(("", "", parts.path or "/", parts.query, ""))

        # Strip auth/API-key headers on cross-origin redirects.
        if origin_key is not None and key != origin_key:
            for hk in list(current_headers):
                if hk.lower() in _SENSITIVE_HEADERS:
                    del current_headers[hk]
        origin_key = key

        raw: bytes | None = None
        status = 0
        resp_headers: dict[str, str] = {}

        for attempt in range(2):
            reused = key in pool
            conn = pool.get(key)
            if conn is None:
                if scheme == "https":
                    conn = http.client.HTTPSConnection(
                        host, port, timeout=timeout, context=_get_ssl_context()
                    )
                else:
                    conn = http.client.HTTPConnection(host, port, timeout=timeout)
                pool[key] = conn
            else:
                conn.timeout = timeout
                if conn.sock is not None:
                    try:
                        conn.sock.settimeout(timeout)
                    except OSError:
                        pass

            try:
                conn.request(current_method, target, body=current_data, headers=current_headers)
                resp = conn.getresponse()
                status = resp.status
                raw = resp.read()
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                if resp_headers.get("connection", "").lower() == "close":
                    conn.close()
                    pool.pop(key, None)
                break
            except _STALE_CONN_ERRORS as err:
                try:
                    conn.close()
                except OSError:
                    pass
                pool.pop(key, None)
                if reused and attempt == 0:
                    continue
                raise RuntimeError(f"Connection error for {current_url}: {err}") from err
            except (TimeoutError, socket.timeout) as err:
                try:
                    conn.close()
                except OSError:
                    pass
                pool.pop(key, None)
                raise RuntimeError(f"Request timed out for {current_url}: {err}") from err
            except ssl.SSLError as err:
                try:
                    conn.close()
                except OSError:
                    pass
                pool.pop(key, None)
                raise RuntimeError(f"Network error for {current_url}: {err}") from err
            except (http.client.HTTPException, OSError) as err:
                try:
                    conn.close()
                except OSError:
                    pass
                pool.pop(key, None)
                raise RuntimeError(f"Connection error for {current_url}: {err}") from err

        if raw is None:
            raise RuntimeError(f"Connection error for {current_url}: no response received")

        if resp_headers.get("content-encoding", "").lower() == "gzip" and raw:
            try:
                raw = gzip.decompress(raw)
            except OSError as err:
                raise RuntimeError(f"Invalid gzip response from {current_url}: {err}") from err

        if status in (301, 302, 303, 307, 308):
            location = resp_headers.get("location")
            if not location:
                raise RuntimeError(f"HTTP {status} redirect without Location for {current_url}")
            current_url = urllib.parse.urljoin(current_url, location)
            if status == 303 or (status in (301, 302) and current_method == "POST"):
                current_method = "GET"
                current_data = None
                for hk in list(current_headers):
                    if hk.lower() in ("content-type", "content-length"):
                        del current_headers[hk]
            continue

        if status >= 400:
            body = raw.decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {status} for {current_url}: {body[:200]}")

        try:
            text = raw.decode("utf-8")
            return json.loads(text)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise RuntimeError(f"Invalid JSON response from {current_url}: {e}") from e

    raise RuntimeError(f"Too many redirects for {url}")


def http_json(
    url: str,
    method: str = "GET",
    payload: Any = None,
    headers: dict[str, str] | None = None,
    timeout: int = 20,
) -> Any:
    """Send an HTTP/HTTPS request (with thread-local keep-alive pooling) and parse JSON safely."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in ("http", "https"):
        raise RuntimeError(f"Unsupported URL scheme for {url}")

    req_headers = {"User-Agent": config.USER_AGENT, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)

    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    if _should_use_keepalive(url):
        return _http_json_keepalive(url, method, data, req_headers, timeout)

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
        text = raw.decode("utf-8")
        return json.loads(text)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.code} for {url}: {body[:200]}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"Network error for {url}: {e.reason}") from e
    except (TimeoutError, socket.timeout) as e:
        raise RuntimeError(f"Request timed out for {url}: {e}") from e
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise RuntimeError(f"Invalid JSON response from {url}: {e}") from e
    except OSError as e:
        raise RuntimeError(f"Connection error for {url}: {e}") from e


def validate_archive_file(path: Path, verify_crc: bool = False) -> None:
    """Validate that a downloaded `.jar`/`.zip` file is a readable, non-corrupt archive."""
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = zf.namelist()
            if not names:
                raise RuntimeError("Downloaded archive is empty")
            if verify_crc:
                bad_member = zf.testzip()
                if bad_member is not None:
                    raise RuntimeError(f"Corrupt archive entry: {bad_member}")
    except zipfile.BadZipFile as err:
        raise RuntimeError(f"Invalid archive file: {err}") from err
    except OSError as err:
        raise RuntimeError(f"Could not validate downloaded archive: {err}") from err


def make_unique_temp_path(directory: Path, filename: str) -> Path:
    """Create a guaranteed-unique temporary `.part` path inside `directory`."""
    directory.mkdir(parents=True, exist_ok=True)
    stem = ui.sanitize_filename(filename, "download")[:60]
    fd, raw_path = tempfile.mkstemp(prefix=f".mcm_{stem}_", suffix=".part", dir=str(directory))
    os.close(fd)
    return Path(raw_path)


def download_file(
    url: str,
    temp_path: Path,
    expected_hash: str | None = None,
    hash_algo: str | None = None,
    validate_zip: bool = True,
    progress: ui.DownloadProgressTracker | None = None,
) -> None:
    """
    Stream a remote file to `temp_path`, checking Content-Length, cryptographic hash
    (when supplied), and archive integrity for `.zip`/`.jar` files.
    Always removes `temp_path` on failure.
    """
    safe_target = safe_url(url)
    if urllib.parse.urlsplit(safe_target).scheme.lower() not in ("http", "https"):
        raise RuntimeError(f"Unsupported download URL scheme for {url}")
    req = urllib.request.Request(safe_target, headers={"User-Agent": config.USER_AGENT})
    hasher = hashlib.new(hash_algo) if (expected_hash and hash_algo) else None
    bytes_written = 0
    content_length: int | None = None

    try:
        with urllib.request.urlopen(req, timeout=60) as resp, open(temp_path, "wb") as out:
            raw_len = resp.headers.get("Content-Length")
            if raw_len and raw_len.strip().isascii() and raw_len.strip().isdigit():
                content_length = int(raw_len.strip())
                if progress is not None:
                    progress.register_total(str(temp_path), content_length)
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                out.write(chunk)
                n = len(chunk)
                bytes_written += n
                if progress is not None:
                    progress.add_bytes(n)
                if hasher:
                    hasher.update(chunk)
    except Exception as err:
        temp_path.unlink(missing_ok=True)
        raise RuntimeError(f"Download failed: {err}") from err

    if bytes_written == 0:
        temp_path.unlink(missing_ok=True)
        raise RuntimeError("Download produced an empty file")

    if content_length is not None and bytes_written != content_length:
        temp_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"Incomplete download ({bytes_written}/{content_length} bytes)"
        )

    verified_hash = False
    if hasher and expected_hash:
        actual = hasher.hexdigest().lower()
        if actual != expected_hash.lower():
            temp_path.unlink(missing_ok=True)
            raise RuntimeError(f"Checksum mismatch ({hash_algo})")
        verified_hash = True

    if validate_zip:
        try:
            # Run full CRC test when no cryptographic hash was available.
            validate_archive_file(temp_path, verify_crc=not verified_hash)
        except RuntimeError:
            temp_path.unlink(missing_ok=True)
            raise


def _murmur2_mix_bytes(filtered_len: int, chunks_iter: Any) -> int:
    """Core 32-bit MurmurHash2 (seed=1) mixer consuming arbitrary byte chunks."""
    m = 0x5BD1E995
    mask = 0xFFFFFFFF
    h = (1 ^ filtered_len) & mask
    carry = b""

    for chunk in chunks_iter:
        if not chunk:
            continue
        data = carry + chunk
        n_blocks = len(data) // 4
        if n_blocks:
            block_bytes = n_blocks * 4
            mv = memoryview(data)[:block_bytes]
            arr = array("I")
            if arr.itemsize == 4:
                arr.frombytes(mv)
                if sys.byteorder != "little":
                    arr.byteswap()
                for k in arr:
                    k = (k * m) & mask
                    k ^= k >> 24
                    k = (k * m) & mask
                    h = ((h * m) & mask) ^ k
            else:
                for (k,) in struct.iter_unpack("<I", mv):
                    k = (k * m) & mask
                    k ^= k >> 24
                    k = (k * m) & mask
                    h = ((h * m) & mask) ^ k
            carry = data[block_bytes:]
        else:
            carry = data

    rem = len(carry)
    if rem == 3:
        h ^= carry[2] << 16
    if rem >= 2:
        h ^= carry[1] << 8
    if rem >= 1:
        h ^= carry[0]
        h = (h * m) & mask

    h ^= h >> 13
    h = (h * m) & mask
    h ^= h >> 15
    return h


def compute_curseforge_fingerprint(raw_bytes: bytes) -> int:
    """
    Compute CurseForge's custom MurmurHash2 fingerprint (32-bit, seed=1).
    CurseForge strips ASCII whitespace bytes (tab, LF, CR, space) prior to hashing.
    """
    filtered = raw_bytes.translate(None, b"\t\n\r ")
    return _murmur2_mix_bytes(len(filtered), (filtered,))


def hash_local_file(
    file_path: Path,
    compute_sha512: bool = True,
    compute_cf_fingerprint: bool = False,
) -> tuple[str | None, int | None]:
    """
    Hash a local file using bounded memory (1 MiB streaming chunks).
    Computes CurseForge's MurmurHash2 only when requested.
    """
    if not compute_sha512 and not compute_cf_fingerprint:
        return None, None

    sha512_hasher = hashlib.sha512() if compute_sha512 else None
    cf_fp: int | None = None

    file_size = file_path.stat().st_size
    if compute_cf_fingerprint and file_size <= config.CF_IN_MEMORY_LIMIT:
        raw = file_path.read_bytes()
        if sha512_hasher:
            sha512_hasher.update(raw)
        cf_fp = compute_curseforge_fingerprint(raw)
        return (sha512_hasher.hexdigest() if sha512_hasher else None), cf_fp

    filtered_len = 0
    with open(file_path, "rb") as fh:
        while True:
            chunk = fh.read(config.HASH_CHUNK_BYTES)
            if not chunk:
                break
            if sha512_hasher:
                sha512_hasher.update(chunk)
            if compute_cf_fingerprint:
                filtered_len += len(chunk.translate(None, b"\t\n\r "))

    if compute_cf_fingerprint:
        def _filtered_chunks() -> Any:
            with open(file_path, "rb") as fh2:
                while True:
                    c_raw = fh2.read(config.HASH_CHUNK_BYTES)
                    if not c_raw:
                        break
                    yield c_raw.translate(None, b"\t\n\r ")

        cf_fp = _murmur2_mix_bytes(filtered_len, _filtered_chunks())

    return (sha512_hasher.hexdigest() if sha512_hasher else None), cf_fp


def compute_file_hash(file_path: Path, algo: str) -> str:
    """Compute a streaming digest (`sha1`, `md5`, or `sha512`) for collision disambiguation."""
    hasher = hashlib.new(algo)
    with open(file_path, "rb") as fh:
        while True:
            chunk = fh.read(config.HASH_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()
