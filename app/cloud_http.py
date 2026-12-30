"""Shared cloud HTTP transport, proxy/DNS/TLS handling, auth signing & anti-double-charge policy.

Provides a single reusable foundation for image generation, video generation,
connectivity probes, and safe media downloads without duplicating proxy, SSRF,
redirect, header-stripping, or error-unwrapping logic across adapters.
"""

from __future__ import annotations

import base64
import codecs
import contextlib
import email.utils
import fnmatch
import hashlib
import hmac
import http.cookiejar
import io
import ipaddress
import json
import logging
import math
import os
import random
import re
import socket
import threading
import time
import unicodedata
import urllib.parse
import uuid
import zlib
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import requests
import urllib3.connection as _urllib3_conn
import urllib3.exceptions as _urllib3_exc
from requests.adapters import HTTPAdapter
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

from app.logging_setup import redact_text

_log = logging.getLogger("naiwa.cloud_http")

DEFAULT_USER_AGENT = "NaiwaStudio/2.0 (CloudClient)"
DEFAULT_MAX_DECOMPRESSED_BYTES = 32 * 1024 * 1024

SENSITIVE_HEADERS_LOWER: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "x-goog-api-key",
        "api-key",
        "apikey",
        "xi-api-key",
        "x-fal-key",
        "x-key",
        "x-token",
        "auth-token",
        "x-auth-token",
        "session-token",
        "x-session-token",
        "x-access-token",
        "x-dashscope-api-key",
        "x-secret",
        "x-secret-key",
        "secret-key",
        "x-access-key",
        "access-key",
        "x-api-secret",
        "x-signature",
        "private-token",
        "cf-access-client-id",
        "cf-access-client-secret",
        "mj-api-secret",
        "x-cashu",
        "cookie",
        "cookie2",
        "set-cookie",
        "referer",
        "origin",
        "model",
    }
)
_SENSITIVE_HEADER_SUFFIXES: tuple[str, ...] = (
    "api-key",
    "api_key",
    "-api-secret",
    "-auth-token",
    "-session-token",
    "-access-token",
    "-secret-key",
)

RETRYABLE_GET_STATUSES: frozenset[int] = frozenset(
    {408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}
)
_ADMIN_PATH_SUFFIXES: tuple[str, ...] = (
    "/console/token",
    "/console/topup",
    "/console/log",
    "/console",
    "/panel",
    "/dashboard",
    "/token",
    "/topup",
    "/login",
    "/pricing",
    "/logs",
)
_BLOCKED_METADATA_HOSTS: frozenset[str] = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata.azure.internal",
        "metadata.aws.internal",
        "metadata.alibaba.internal",
        "metadata.tencentyun.internal",
        "metadata.internal",
        "instance-data",
    }
)
_BLOCKED_METADATA_IPS_V4: frozenset[ipaddress.IPv4Address] = frozenset(
    {
        ipaddress.IPv4Address("169.254.169.254"),
        ipaddress.IPv4Address("169.254.170.2"),
        ipaddress.IPv4Address("100.100.100.200"),
    }
)
_BLOCKED_METADATA_IPS_V6: frozenset[ipaddress.IPv6Address] = frozenset(
    {
        ipaddress.IPv6Address("fd00:ec2::254"),
    }
)
_NAT64_NET = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_NET = ipaddress.IPv6Network("64:ff9b:1::/48")
_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")
_RFC1918_NETS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)
_THIS_NET_V4 = ipaddress.IPv4Network("0.0.0.0/8")
_FAKE_IP_V4 = ipaddress.IPv4Network("198.18.0.0/15")
_LINK_LOCAL_V4 = ipaddress.IPv4Network("169.254.0.0/16")
_LINK_LOCAL_V6 = ipaddress.IPv6Network("fe80::/10")
_SITE_LOCAL_V6 = ipaddress.IPv6Network("fec0::/10")
_ULA_V6 = ipaddress.IPv6Network("fc00::/7")
_IPV4_LABEL_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$",
    re.IGNORECASE,
)
_IDNA_DOTS_RE = re.compile(r"[\u3002\uff0e\uff61]")
_CHARSET_PARAM_RE = re.compile(r"""charset\s*=\s*["']?([A-Za-z0-9._+-]+)["']?""", re.IGNORECASE)
_VERSION_SEG_RE = re.compile(r"/v\d+(?:(?:alpha|beta)\d*)?(?:/|$)", re.IGNORECASE)
_RETRY_BACKOFF_SCHEDULE: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0, 5.0)
_TRUSTSTORE_LOCK = threading.Lock()
_TRUSTSTORE_INJECTED = False
_AUDIT_LOCK = threading.Lock()
_THREAD_LOCAL = threading.local()

_TRACE_HEADER_KEYS: tuple[str, ...] = (
    "x-request-id",
    "openai-processing-ms",
    "x-oneapi-request-id",
    "x-newapi-request-id",
    "x-dashscope-request-id",
    "x-tt-logid",
    "x-amzn-requestid",
    "x-tc-requestid",
    "cf-ray",
)
_CN_ERROR_MARKERS: tuple[str, ...] = (
    "当前分组上游负载已饱和",
    "无可用渠道",
    "该令牌无权使用模型",
    "令牌额度已用尽",
    "预扣费失败",
    "余额不足",
    "欠费",
    "web_risk_control_message_reject_generation",
)
_RETRYABLE_NET_ERRORS = (
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.SSLError,
)
_SAFE_QUERY_KEYS = frozenset({"api-version", "key"})
_OPENAI_COMPAT_SUFFIXES = frozenset(
    {
        "/chat/completions",
        "/v1/chat/completions",
        "/images/generations",
        "/v1/images/generations",
        "/images/edits",
        "/v1/images/edits",
        "/models",
        "/v1/models",
    }
)
_MAX_THREAD_SESSIONS = 16
_GLOBAL_PROXY_FINGERPRINT_LOCK = threading.Lock()


class _RejectAllCookiePolicy(http.cookiejar.DefaultCookiePolicy):
    """Cookie policy blocking all Set-Cookie storage and Cookie replay across API keys."""

    def __init__(self) -> None:
        super().__init__(allowed_domains=[])

    def set_ok(self, cookie: Any, request: Any) -> bool:
        return False

    def return_ok(self, cookie: Any, request: Any) -> bool:
        return False

    def domain_return_ok(self, domain: str, request: Any) -> bool:
        return False

    def path_return_ok(self, path: str, request: Any) -> bool:
        return False


_REJECT_ALL_COOKIES = _RejectAllCookiePolicy()


class _NullCookieJar(requests.cookies.RequestsCookieJar):
    """Cookie jar that discards all stored or manually set cookies."""

    def __init__(self, policy: Any = None) -> None:
        super().__init__(policy=_REJECT_ALL_COOKIES)

    def set(self, name: str, value: str | None, **kwargs: Any) -> Any:  # type: ignore[override]
        return None

    def set_cookie(self, cookie: Any, *args: Any, **kwargs: Any) -> None:
        return None

    def update(self, other: Any) -> None:  # type: ignore[override]
        return None

    def add_cookie_header(self, request: Any) -> None:
        return None

    def extract_cookies(self, response: Any, request: Any) -> None:
        return None


def _disable_session_cookies(sess: requests.Session) -> None:
    try:
        if not isinstance(sess.cookies, _NullCookieJar):
            sess.cookies = _NullCookieJar()
        else:
            sess.cookies.set_policy(_REJECT_ALL_COOKIES)
            sess.cookies.clear()
    except Exception:
        pass


def inject_system_truststore() -> bool:
    """Idempotently inject OS root certificate store (Windows/macOS/Linux) into Python SSL."""
    global _TRUSTSTORE_INJECTED
    with _TRUSTSTORE_LOCK:
        if _TRUSTSTORE_INJECTED:
            return True
        try:
            import truststore  # type: ignore[import-not-found]

            truststore.inject_into_ssl()
            _TRUSTSTORE_INJECTED = True
            return True
        except Exception:
            return False


def decode_bytes_with_charset(raw: bytes, content_type: str = "") -> str:
    """Decode response bytes honoring BOM and HTTP `Content-Type` charset, with safe fallbacks."""
    if not raw:
        return ""
    data = bytes(raw)

    # 1. Check explicit Unicode BOMs first (UTF-32 before UTF-16 because prefixes overlap)
    if data.startswith(b"\xff\xfe\x00\x00"):
        return data.decode("utf-32", errors="replace").replace("\x00", "")
    if data.startswith(b"\x00\x00\xfe\xff"):
        return data.decode("utf-32", errors="replace").replace("\x00", "")
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig", errors="replace").replace("\x00", "")
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16", errors="replace").replace("\x00", "")

    # 2. Try charset declared in HTTP Content-Type header
    if content_type:
        m = _CHARSET_PARAM_RE.search(content_type)
        if m:
            raw_cs = m.group(1).strip().lower()
            alias_map = {
                "utf8": "utf-8",
                "utf-8": "utf-8",
                "utf16": "utf-16",
                "utf16le": "utf-16-le",
                "utf16be": "utf-16-be",
                "gb2312": "gb18030",
                "gbk": "gb18030",
                "gb_2312-80": "gb18030",
                "gb18030": "gb18030",
                "latin1": "latin-1",
                "iso-8859-1": "latin-1",
                "iso8859-1": "latin-1",
                "ascii": "ascii",
                "us-ascii": "ascii",
            }
            norm_cs = alias_map.get(raw_cs, raw_cs)
            try:
                codec_info = codecs.lookup(norm_cs)
                canon_name = codec_info.name.lower()
                if canon_name in _SAFE_HTTP_CHARSETS or norm_cs.lower() in _SAFE_HTTP_CHARSETS:
                    # Without BOM, probe UTF-16 endianness using null-byte parity before falling back
                    candidates = _utf16_endian_candidates(data) if canon_name == "utf-16" else (codec_info.name,)
                    for enc in candidates:
                        try:
                            return data.decode(enc, errors="strict").replace("\x00", "")
                        except UnicodeDecodeError:
                            continue
            except LookupError:
                pass

    # 3. Heuristic UTF-16 without BOM/charset (alternating null bytes)
    if len(data) >= 4 and len(data) % 2 == 0:
        even_nulls = data[0::2].count(0)
        odd_nulls = data[1::2].count(0)
        half = len(data) // 2
        if odd_nulls > half * 0.3 and even_nulls < half * 0.1:
            try:
                return data.decode("utf-16-le", errors="strict").replace("\x00", "")
            except UnicodeDecodeError:
                pass
        if even_nulls > half * 0.3 and odd_nulls < half * 0.1:
            try:
                return data.decode("utf-16-be", errors="strict").replace("\x00", "")
            except UnicodeDecodeError:
                pass

    # 4. UTF-8 -> GB18030 -> GBK -> Latin-1 strict cascade
    for enc in ("utf-8", "gb18030", "gbk", "latin-1"):
        try:
            return data.decode(enc, errors="strict").replace("\x00", "")
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", errors="replace").replace("\x00", "")


_SAFE_HTTP_CHARSETS: frozenset[str] = frozenset(
    {
        "utf-8",
        "utf-16",
        "utf-16-le",
        "utf-16-be",
        "utf-32",
        "utf-32-le",
        "utf-32-be",
        "gb18030",
        "gbk",
        "gb2312",
        "big5",
        "big5hkscs",
        "shift_jis",
        "cp932",
        "euc-jp",
        "euc-kr",
        "cp949",
        "latin-1",
        "iso8859-1",
        "iso8859-2",
        "iso8859-15",
        "cp1250",
        "cp1251",
        "cp1252",
        "cp1254",
        "cp1256",
        "koi8-r",
        "ascii",
    }
)


def _utf16_endian_candidates(data: bytes) -> tuple[str, str]:
    """Pick LE vs BE first using null-byte parity heuristic for BOM-less UTF-16 payloads."""
    if len(data) >= 2 and len(data) % 2 == 0:
        even_nulls = data[0::2].count(0)
        odd_nulls = data[1::2].count(0)
        if even_nulls > odd_nulls:
            return ("utf-16-be", "utf-16-le")
        if odd_nulls > even_nulls:
            return ("utf-16-le", "utf-16-be")
    return ("utf-16-le", "utf-16-be")


def _normalize_hostname(host: str) -> str:
    """Normalize hostname casing, surrounding IPv6 brackets, and trailing dot."""
    clean = (host or "").strip()
    if clean.startswith("[") and "]" in clean:
        clean = clean[1 : clean.index("]")]
    return clean.rstrip(".").lower()


def _normalize_host_nfkc_for_security(host: str) -> tuple[str, bool, str]:
    """NFKC + IDNA dot normalization before SSRF validation."""
    raw = str(host or "").strip()
    if not raw:
        return "", False, "接口地址缺少有效主机名。"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in raw):
        return "", False, "接口地址主机名包含非法空白或控制字符。"
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    mapped = _IDNA_DOTS_RE.sub(".", raw)
    norm = unicodedata.normalize("NFKC", mapped).rstrip(".").lower()
    if not norm:
        return "", False, "接口地址缺少有效主机名。"
    if any(ch in norm for ch in ("/", "\\", "@", "?", "#", "%", " ")):
        return "", False, "接口地址主机名包含非法字符。"
    if norm.startswith(".") or ".." in norm:
        return "", False, "接口地址主机名不合法。"
    if ":" in norm:
        try:
            ipaddress.IPv6Address(norm)
            return norm, True, ""
        except ValueError:
            return "", False, "接口地址主机名格式不合法。"
    if not norm.isascii():
        try:
            norm = norm.encode("idna").decode("ascii").rstrip(".").lower()
        except UnicodeError:
            return "", False, "接口地址主机名包含非法国际化字符。"
    if not norm or norm.startswith(".") or ".." in norm:
        return "", False, "接口地址主机名不合法。"
    return norm, True, ""


def _has_ambiguous_leading_zero_ipv4(host: str) -> bool:
    """Reject ambiguous leading-zero dotted IPv4 forms containing 8 or 9 (e.g. `08.0.0.1`)."""
    raw = (host or "").strip().strip("[]").rstrip(".")
    parts = raw.split(".")
    if not (1 <= len(parts) <= 4) or not all(parts):
        return False
    all_num_or_hex = True
    has_bad_leading_zero = False
    for p in parts:
        pl = p.lower()
        if pl.startswith("0x") and len(pl) > 2:
            if not all(ch in "0123456789abcdef" for ch in pl[2:]):
                all_num_or_hex = False
                break
        elif pl.isdigit():
            if len(pl) > 1 and pl.startswith("0") and any(ch in "89" for ch in pl):
                has_bad_leading_zero = True
        else:
            all_num_or_hex = False
            break
    return all_num_or_hex and has_bad_leading_zero


def _is_blocked_metadata_host(norm_host: str) -> bool:
    low = _normalize_hostname(norm_host)
    if not low:
        return False
    for meta in _BLOCKED_METADATA_HOSTS:
        if low == meta or low.endswith(f".{meta}"):
            return True
    return False


_PROXY_HOSTPORT_RE = re.compile(
    r"^(?P<hp>(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._-]+)(?::\d{1,5})?)(?P<tail>[/?#].*)?$"
)


def _hostport_is_strong(hp: str) -> bool:
    if hp.startswith("["):
        return True
    host_only = hp.split(":", 1)[0].lower()
    return (":" in hp) or ("." in host_only) or (host_only == "localhost")


def _normalize_proxy_scheme(raw_proxy: str) -> str:
    val = (raw_proxy or "").strip()
    if not val or any(ch in val for ch in ("\r", "\n", "\t", " ", ";")):
        return ""
    if "://" not in val:
        # Reject raw `k=v` entries (e.g. `socks=127.0.0.1:1080`) passed directly
        first_seg = val.split("/", 1)[0]
        if "=" in first_seg:
            return ""
        val = f"http://{val}"
    scheme_part, rest = val.split("://", 1)
    scheme = scheme_part.lower()
    if scheme not in ("http", "https", "socks", "socks4", "socks4a", "socks5", "socks5h"):
        return ""
    if scheme in ("socks", "socks5"):
        scheme = "socks5h"
    elif scheme == "socks4":
        scheme = "socks4a"

    userinfo = ""
    hostport = ""
    path_q = ""
    if "@" in rest:
        # If `rest` itself starts with a valid `host[:port]` followed by path/query/fragment,
        # every `@` belongs to the path (e.g. `http://proxy:8080/foo@bar`).
        m_direct = _PROXY_HOSTPORT_RE.match(rest)
        if m_direct:
            hostport = m_direct.group("hp")
            path_q = m_direct.group("tail") or ""
        else:
            # Otherwise userinfo precedes `@`; allow `/` and `@` inside password while rejecting `@` in path.
            first_match: tuple[str, str, str] | None = None
            strong_match: tuple[str, str, str] | None = None
            pos = rest.find("@")
            while pos != -1:
                cand_user = rest[:pos]
                cand_after = rest[pos + 1 :]
                m_hp = _PROXY_HOSTPORT_RE.match(cand_after)
                if m_hp:
                    hp = m_hp.group("hp")
                    tail = m_hp.group("tail") or ""
                    if first_match is None:
                        first_match = (cand_user, hp, tail)
                    if strong_match is None and _hostport_is_strong(hp):
                        strong_match = (cand_user, hp, tail)
                        break
                pos = rest.find("@", pos + 1)
            chosen = strong_match or first_match
            if chosen is None:
                return ""
            userinfo, hostport, path_q = chosen
        if userinfo:
            if ":" in userinfo:
                user, pwd = userinfo.split(":", 1)
                user_enc = urllib.parse.quote(urllib.parse.unquote(user), safe="")
                pwd_enc = urllib.parse.quote(urllib.parse.unquote(pwd), safe="")
                authority = f"{user_enc}:{pwd_enc}@{hostport}"
            else:
                user_enc = urllib.parse.quote(urllib.parse.unquote(userinfo), safe="")
                authority = f"{user_enc}@{hostport}"
        else:
            authority = hostport
    else:
        if "/" in rest:
            hostport, tail = rest.split("/", 1)
            path_q = "/" + tail
        else:
            hostport, path_q = rest, ""
        authority = hostport

    if not hostport:
        return ""
    if "=" in hostport:
        return ""
    try:
        parsed_hp = urllib.parse.urlsplit(f"{scheme}://{authority}{path_q}")
        port = parsed_hp.port
        host = parsed_hp.hostname
    except ValueError:
        return ""
    if not host:
        return ""
    # SOCKS proxies MUST specify an explicit valid integer port (1..65535)
    if scheme.startswith("socks") and (port is None or not (1 <= port <= 65535)):
        return ""
    if port is not None and not (1 <= port <= 65535):
        return ""
    return f"{scheme}://{authority}{path_q}"


def _parse_windows_proxy_string(server_str: str) -> dict[str, str]:
    """Parse Windows registry or WinHTTP PAC proxy directives (`http=`, `PROXY `, `SOCKS `, `DIRECT`, `;`)."""
    raw = str(server_str or "").strip()
    if not raw:
        return {}
    if raw.upper() == "DIRECT":
        return {}

    proxies: dict[str, str] = {}
    if "=" in raw:
        for part in raw.split(";"):
            seg = part.strip()
            if not seg or seg.upper() == "DIRECT" or "=" not in seg:
                continue
            k, v = seg.split("=", 1)
            k_low = k.strip().lower()
            raw_v = v.strip()
            if not raw_v or raw_v.upper() == "DIRECT":
                continue
            if k_low in ("socks", "socks5") and "://" not in raw_v:
                raw_v = f"socks5h://{raw_v}"
            elif k_low == "socks4" and "://" not in raw_v:
                raw_v = f"socks4a://{raw_v}"
            norm_v = _normalize_proxy_scheme(raw_v)
            if not norm_v:
                continue
            if k_low in ("http", "https"):
                # Windows `https=host:port` means HTTP CONNECT tunnel, not TLS-to-proxy
                if norm_v.startswith("https://") and not raw_v.lower().startswith("https://"):
                    norm_v = "http://" + norm_v[len("https://") :]
                proxies[k_low] = norm_v
            elif k_low in ("socks", "socks4", "socks5"):
                proxies.setdefault("http", norm_v)
                proxies.setdefault("https", norm_v)
        return proxies

    for part in raw.split(";"):
        seg = part.strip()
        if not seg:
            continue
        up = seg.upper()
        if up == "DIRECT":
            # If the very first directive is DIRECT, honor direct connection
            if not proxies:
                return {}
            continue
        m_pref = re.match(r"^(PROXY|HTTP|HTTPS|SOCKS5|SOCKS4|SOCKS)\s+(.+)$", seg, flags=re.IGNORECASE)
        if m_pref:
            kind = m_pref.group(1).upper()
            addr = m_pref.group(2).strip()
            if not addr:
                continue
            if kind in ("SOCKS", "SOCKS5") and "://" not in addr:
                addr = f"socks5h://{addr}"
            elif kind == "SOCKS4" and "://" not in addr:
                addr = f"socks4a://{addr}"
            elif kind == "HTTPS" and "://" not in addr:
                addr = f"https://{addr}"
            norm = _normalize_proxy_scheme(addr)
            if not norm:
                continue
            proxies.setdefault("http", norm)
            proxies.setdefault("https", norm)
            return proxies
        norm = _normalize_proxy_scheme(seg)
        if norm:
            proxies.setdefault("http", norm)
            proxies.setdefault("https", norm)
            return proxies
    return proxies


def _unwrap_ipv4_embedded(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None:
        return mapped
    if isinstance(ip_obj, ipaddress.IPv6Address) and (ip_obj in _NAT64_NET or ip_obj in _NAT64_LOCAL_NET):
        return ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF)
    return ip_obj


def _parse_bypass_target(target: str) -> tuple[str, str, int | None]:
    """Parse either a full URL or a bare host/host:port/IPv6 string for bypass matching."""
    raw = (target or "").strip()
    if not raw:
        return "", "", None
    if "://" in raw:
        try:
            parsed = urllib.parse.urlsplit(raw)
            scheme = parsed.scheme.lower()
            host = _normalize_hostname(parsed.hostname or "")
            port = parsed.port
            if port is None:
                port = 443 if scheme == "https" else (80 if scheme == "http" else None)
            return scheme, host, port
        except ValueError:
            return "", "", None
    if raw.startswith("[") and "]" in raw:
        end_b = raw.index("]")
        host = _normalize_hostname(raw[1:end_b])
        rest = raw[end_b + 1 :]
        port = None
        if rest.startswith(":") and rest[1:].isdigit():
            port = int(rest[1:])
        return "", host, port
    if raw.count(":") == 1:
        h_part, p_part = raw.split(":", 1)
        if p_part.isdigit():
            return "", _normalize_hostname(h_part), int(p_part)
    return "", _normalize_hostname(raw), None


def _parse_bypass_rule_parts(rule: str) -> tuple[str, str, int | None, bool]:
    """Parse a bypass rule into `(scheme, host_or_cidr, port, is_cidr)` supporting `[::1]`, `[::1]/128`, schemes & ports."""
    entry = rule.strip().lower()
    scheme = ""
    if "://" in entry:
        scheme, entry = entry.split("://", 1)
        if "/" in entry:
            # Strip trailing path unless it looks like a CIDR suffix `/digits`
            head, tail = entry.split("/", 1)
            entry = f"{head}/{tail}" if tail.isdigit() else head
    if "/" in entry:
        net_part, mask_part = entry.rsplit("/", 1)
        if mask_part.isdigit():
            net_host = net_part.strip()
            if net_host.startswith("[") and net_host.endswith("]"):
                net_host = net_host[1:-1]
            return scheme, f"{net_host}/{mask_part}", None, True
    port: int | None = None
    if entry.startswith("[") and "]" in entry:
        end_b = entry.index("]")
        host_part = entry[1:end_b]
        rest = entry[end_b + 1 :]
        if rest.startswith(":") and rest[1:].isdigit():
            port = int(rest[1:])
        return scheme, host_part.rstrip("."), port, False
    if entry.count(":") == 1:
        h_part, p_part = entry.split(":", 1)
        if p_part.isdigit():
            return scheme, h_part.rstrip("."), int(p_part), False
    return scheme, entry.rstrip("."), None, False


def _is_bypass_loopback(low_host: str, host_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None) -> bool:
    if _is_localhost_name(low_host):
        return True
    if host_ip is not None:
        unwrapped = _unwrap_ipv4_embedded(host_ip)
        return bool(unwrapped.is_loopback)
    return False


def _host_matches_bypass(host: str, bypass_entries: list[str]) -> bool:
    """Evaluate Chromium/Windows-compatible proxy bypass rules (last match wins, CIDR, IPv6, `<local>`, `<-loopback>`)."""
    target_scheme, low_host, target_port = _parse_bypass_target(host)
    if not low_host:
        return False
    host_ip = _parse_literal_ip_strict(low_host)
    host_ip_unwrapped = _unwrap_ipv4_embedded(host_ip) if host_ip is not None else None
    is_loop = _is_bypass_loopback(low_host, host_ip)

    # Last matching rule wins (matches Chromium ProxyBypassRules semantics for `<-loopback>`)
    matched: bool | None = None
    for raw in bypass_entries:
        entry = (raw or "").strip().lower()
        if not entry:
            continue
        if entry == "*":
            matched = True
            continue
        if entry == "<-loopback>":
            if is_loop:
                matched = False
            continue
        if entry == "<local>":
            if (host_ip is None and "." not in low_host) or is_loop:
                matched = True
            continue

        rule_scheme, rule_host, rule_port, is_cidr = _parse_bypass_rule_parts(entry)
        if rule_scheme and target_scheme and rule_scheme != target_scheme:
            continue
        if rule_scheme and not target_scheme:
            continue
        if rule_port is not None:
            if target_port is None or rule_port != target_port:
                continue

        if is_cidr:
            if host_ip is not None:
                try:
                    net = ipaddress.ip_network(rule_host, strict=False)
                    if (
                        (isinstance(host_ip, type(net.network_address)) and host_ip in net)
                        or (
                            host_ip_unwrapped is not None
                            and isinstance(host_ip_unwrapped, type(net.network_address))
                            and host_ip_unwrapped in net
                        )
                    ):
                        matched = True
                except ValueError:
                    pass
            continue

        # Literal IP comparison (handles expanded vs compressed IPv6 and IPv4-mapped forms)
        rule_ip = _parse_literal_ip_strict(rule_host) if "*" not in rule_host else None
        if rule_ip is not None and host_ip is not None:
            rule_unwrapped = _unwrap_ipv4_embedded(rule_ip)
            if host_ip == rule_ip or host_ip_unwrapped == rule_unwrapped:
                matched = True
            continue

        if rule_host.startswith("."):
            bare = rule_host[1:]
            if low_host == bare or low_host.endswith(rule_host):
                matched = True
        elif rule_host.startswith("*."):
            bare = rule_host[2:]
            if low_host.endswith(f".{bare}"):
                matched = True
        elif "*" in rule_host:
            if fnmatch.fnmatch(low_host, rule_host):
                matched = True
        elif low_host == rule_host or low_host.endswith(f".{rule_host}"):
            matched = True
    return bool(matched)


def _resolve_windows_pac_proxy(url: str, pac_url: str) -> dict[str, str]:
    """Query Windows WinHTTP for a PAC AutoConfigURL proxy safely; return `{}` on any failure."""
    if os.name != "nt" or not pac_url:
        return {}
    try:
        import ctypes
        import ctypes.wintypes as wt

        class _WINHTTP_AUTOPROXY_OPTIONS(ctypes.Structure):
            _fields_ = [
                ("dwFlags", wt.DWORD),
                ("dwAutoDetectFlags", wt.DWORD),
                ("lpszAutoConfigUrl", wt.LPCWSTR),
                ("lpvReserved", wt.LPVOID),
                ("dwReserved", wt.DWORD),
                ("fAutoLogonIfChallenged", wt.BOOL),
            ]

        class _WINHTTP_PROXY_INFO(ctypes.Structure):
            # MUST use c_void_p so ctypes does NOT copy LPWSTR to a Python str before GlobalFree!
            _fields_ = [
                ("dwAccessType", wt.DWORD),
                ("lpszProxy", ctypes.c_void_p),
                ("lpszProxyBypass", ctypes.c_void_p),
            ]

        winhttp = ctypes.windll.winhttp
        kernel32 = ctypes.windll.kernel32
        winhttp.WinHttpOpen.restype = wt.HANDLE
        winhttp.WinHttpOpen.argtypes = [wt.LPCWSTR, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD]
        winhttp.WinHttpGetProxyForUrl.restype = wt.BOOL
        winhttp.WinHttpGetProxyForUrl.argtypes = [
            wt.HANDLE,
            wt.LPCWSTR,
            ctypes.POINTER(_WINHTTP_AUTOPROXY_OPTIONS),
            ctypes.POINTER(_WINHTTP_PROXY_INFO),
        ]
        winhttp.WinHttpCloseHandle.argtypes = [wt.HANDLE]
        kernel32.GlobalFree.argtypes = [wt.HGLOBAL]
        kernel32.GlobalFree.restype = wt.HGLOBAL

        WINHTTP_ACCESS_TYPE_NO_PROXY = 1
        WINHTTP_AUTOPROXY_CONFIG_URL = 0x00000002
        WINHTTP_ACCESS_TYPE_NAMED_PROXY = 3

        session = winhttp.WinHttpOpen("NaiwaStudio/2.0", WINHTTP_ACCESS_TYPE_NO_PROXY, None, None, 0)
        if not session:
            return {}
        try:
            opts = _WINHTTP_AUTOPROXY_OPTIONS()
            opts.dwFlags = WINHTTP_AUTOPROXY_CONFIG_URL
            opts.lpszAutoConfigUrl = pac_url
            opts.fAutoLogonIfChallenged = False
            info = _WINHTTP_PROXY_INFO()
            ok = winhttp.WinHttpGetProxyForUrl(session, url, ctypes.byref(opts), ctypes.byref(info))
            if not ok:
                return {}
            try:
                if info.dwAccessType == WINHTTP_ACCESS_TYPE_NAMED_PROXY and info.lpszProxy:
                    proxy_str = ctypes.wstring_at(info.lpszProxy)
                    bypass_str = ctypes.wstring_at(info.lpszProxyBypass) if info.lpszProxyBypass else ""
                    if bypass_str:
                        bypass_list = [x for x in re.split(r"[,;\s]+", bypass_str) if x.strip()]
                        if bypass_list and _host_matches_bypass(url, bypass_list):
                            return {}
                    return _parse_windows_proxy_string(proxy_str)
            finally:
                if info.lpszProxy:
                    kernel32.GlobalFree(wt.HGLOBAL(info.lpszProxy))
                if info.lpszProxyBypass:
                    kernel32.GlobalFree(wt.HGLOBAL(info.lpszProxyBypass))
        finally:
            winhttp.WinHttpCloseHandle(session)
    except Exception:
        return {}
    return {}


def _read_windows_registry_proxies(url: str) -> dict[str, str]:
    if os.name != "nt":
        return {}
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return {}
    enabled = 0
    proxy_server = ""
    proxy_override = ""
    pac_url = ""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            try:
                enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            except OSError:
                enabled = 0
            try:
                proxy_server, _ = winreg.QueryValueEx(key, "ProxyServer")
            except OSError:
                proxy_server = ""
            try:
                proxy_override, _ = winreg.QueryValueEx(key, "ProxyOverride")
            except OSError:
                proxy_override = ""
            try:
                pac_url, _ = winreg.QueryValueEx(key, "AutoConfigURL")
            except OSError:
                pac_url = ""
    except OSError:
        return {}

    if not enabled:
        pac_str = str(pac_url or "").strip()
        return _resolve_windows_pac_proxy(url, pac_str) if pac_str else {}

    server_str = str(proxy_server or "").strip()
    if not server_str:
        pac_str = str(pac_url or "").strip()
        return _resolve_windows_pac_proxy(url, pac_str) if pac_str else {}
    bypass_list = [x for x in re.split(r"[,;\s]+", str(proxy_override or "")) if x.strip()]
    if bypass_list and _host_matches_bypass(url, bypass_list):
        return {}

    return _parse_windows_proxy_string(server_str)


def resolve_proxy_config(url: str) -> dict[str, str]:
    """Return normalized proxy dict from explicit env vars or Windows registry/PAC."""
    no_proxy_raw = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    if no_proxy_raw:
        bypass_entries = [x for x in re.split(r"[,;\s]+", no_proxy_raw) if x.strip()]
        if bypass_entries and _host_matches_bypass(url, bypass_entries):
            return {}

    env_map = {k.lower(): v for k, v in os.environ.items() if v}
    out: dict[str, str] = {}
    all_px = _normalize_proxy_scheme(str(env_map.get("all_proxy") or ""))
    socks_px = _normalize_proxy_scheme(str(env_map.get("socks_proxy") or ""))
    http_px = _normalize_proxy_scheme(str(env_map.get("http_proxy") or ""))
    https_px = _normalize_proxy_scheme(str(env_map.get("https_proxy") or ""))
    fallback_px = socks_px or all_px
    if http_px or fallback_px:
        out["http"] = http_px or fallback_px
    if https_px or fallback_px:
        out["https"] = https_px or fallback_px
    if not out:
        out.update(_read_windows_registry_proxies(url))
    return out


def _proxy_fingerprint(proxies: dict[str, str] | None) -> str:
    if not proxies:
        return "direct"
    items = sorted((str(k).lower(), str(v)) for k, v in proxies.items() if v)
    return hashlib.sha256(json.dumps(items, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]


def should_use_proxy(url: str) -> bool:
    """Return True when `url` should be routed through an HTTP(S)/SOCKS proxy."""
    try:
        proxies = resolve_proxy_config(url)
        if not proxies:
            return False
        selected = requests.utils.select_proxy(url, proxies)
        return bool(selected)
    except Exception:
        return False


def _parse_literal_ip_strict(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse standard IPv4/IPv6 plus legacy non-standard IPv4 forms (hex, octal, decimal, shorthand, fullwidth)."""
    raw = (host or "").strip().strip("[]")
    if not raw:
        return None
    raw = _IDNA_DOTS_RE.sub(".", raw)
    raw = unicodedata.normalize("NFKC", raw).rstrip(".")
    if not raw:
        return None
    try:
        return ipaddress.ip_address(raw)
    except ValueError:
        pass
    parts = raw.split(".")
    if 1 <= len(parts) <= 4 and all(parts):
        vals: list[int] = []
        ok = True
        for p in parts:
            pl = p.lower()
            try:
                if pl.startswith("0x") and len(pl) > 2:
                    vals.append(int(pl, 16))
                elif pl.startswith("0") and len(pl) > 1:
                    if all(ch in "01234567" for ch in pl):
                        vals.append(int(pl, 8))
                    else:
                        # Ambiguous leading zero with 8/9 is NOT parsed as decimal
                        ok = False
                        break
                elif pl.isdigit():
                    vals.append(int(pl, 10))
                else:
                    ok = False
                    break
            except ValueError:
                ok = False
                break
        if ok:
            try:
                if len(vals) == 1 and 0 <= vals[0] <= 0xFFFFFFFF:
                    return ipaddress.IPv4Address(vals[0])
                if len(vals) == 2 and 0 <= vals[0] <= 255 and 0 <= vals[1] <= 0xFFFFFF:
                    return ipaddress.IPv4Address((vals[0] << 24) | vals[1])
                if len(vals) == 3 and 0 <= vals[0] <= 255 and 0 <= vals[1] <= 255 and 0 <= vals[2] <= 0xFFFF:
                    return ipaddress.IPv4Address((vals[0] << 24) | (vals[1] << 16) | vals[2])
                if len(vals) == 4 and all(0 <= v <= 255 for v in vals):
                    return ipaddress.IPv4Address((vals[0] << 24) | (vals[1] << 16) | (vals[2] << 8) | vals[3])
            except ValueError:
                return None
    return None


def is_valid_private_lan_hostname(hostname: str) -> bool:
    """True for valid non-bare `.local` / `.ts.net` LAN hostnames (shared single source of truth)."""
    low = _normalize_hostname(hostname)
    if not low or ".." in low:
        return False
    for suffix in (".local", ".ts.net"):
        if low.endswith(suffix):
            prefix = low[: -len(suffix)]
            return bool(prefix and _IPV4_LABEL_RE.match(prefix))
    return False


def is_private_lan_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True ONLY for RFC1918 / CGNAT 100.64/10 (excl. cloud metadata) / ULA fc00::/7 (excl. AWS metadata)."""
    ip_obj = _unwrap_ipv4_embedded(ip_obj)
    if ip_obj.is_multicast or ip_obj.is_unspecified or ip_obj.is_loopback or ip_obj.is_link_local:
        return False
    if isinstance(ip_obj, ipaddress.IPv4Address):
        if ip_obj in _BLOCKED_METADATA_IPS_V4 or ip_obj in _THIS_NET_V4 or ip_obj in _LINK_LOCAL_V4 or ip_obj in _FAKE_IP_V4:
            return False
        if ip_obj in _CGNAT_NET:
            return True
        return any(ip_obj in net for net in _RFC1918_NETS)
    if ip_obj in _BLOCKED_METADATA_IPS_V6 or ip_obj in _LINK_LOCAL_V6 or ip_obj in _SITE_LOCAL_V6:
        return False
    if ip_obj.sixtofour is not None or ip_obj.teredo is not None:
        return False
    return ip_obj in _ULA_V6


def _is_ip_allowed(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_loopback: bool,
    allow_private_lan: bool,
) -> bool:
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None:
        ip_obj = mapped

    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj in _BLOCKED_METADATA_IPS_V6:
            return False
        if ip_obj in _NAT64_NET or ip_obj in _NAT64_LOCAL_NET:
            embedded_v4 = ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF)
            return _is_ip_allowed(
                embedded_v4,
                allow_loopback=allow_loopback,
                allow_private_lan=allow_private_lan,
            )
        if ip_obj.sixtofour is not None:
            return _is_ip_allowed(
                ip_obj.sixtofour,
                allow_loopback=allow_loopback,
                allow_private_lan=allow_private_lan,
            )
        if ip_obj.teredo is not None:
            server_ip, client_ip = ip_obj.teredo
            return _is_ip_allowed(
                server_ip,
                allow_loopback=allow_loopback,
                allow_private_lan=allow_private_lan,
            ) and _is_ip_allowed(
                client_ip,
                allow_loopback=allow_loopback,
                allow_private_lan=allow_private_lan,
            )
        if ip_obj in _SITE_LOCAL_V6 or ip_obj in _LINK_LOCAL_V6:
            return False

    if ip_obj.is_multicast or ip_obj.is_unspecified or ip_obj.is_link_local:
        return False
    if isinstance(ip_obj, ipaddress.IPv4Address):
        if ip_obj in _BLOCKED_METADATA_IPS_V4 or ip_obj in _LINK_LOCAL_V4 or ip_obj in _THIS_NET_V4 or ip_obj in _FAKE_IP_V4:
            return False
    if ip_obj.is_loopback:
        return bool(allow_loopback)
    if allow_private_lan and is_private_lan_ip(ip_obj):
        return True
    if ip_obj.is_reserved or ip_obj.is_private or not ip_obj.is_global:
        return False
    return True


def _is_localhost_name(host: str) -> bool:
    low = _normalize_hostname(host)
    return low == "localhost" or low.endswith(".localhost")


@dataclass
class UrlResolutionResult:
    status: str  # "ALLOWED_IPS" | "FAKE_IP_PROXY_ONLY" | "DNS_FAILED" | "BLOCKED"
    ips: list[str] = field(default_factory=list)
    reason: str = ""


def validate_target_url(
    url: str,
    *,
    allow_loopback: bool = False,
    allow_private_lan: bool = False,
) -> tuple[bool, str]:
    """Strictly validate target URL BEFORE proxy routing (NFKC, metadata, SSRF literals, fragments, :0)."""
    raw = str(url or "")
    if not raw or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return False, "接口地址包含非法控制字符或为空。"
    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError:
        return False, "接口地址格式或端口无效。"
    if parsed.scheme.lower() not in ("http", "https"):
        return False, "接口地址只允许 http 或 https 协议。"
    if parsed.fragment:
        return False, "接口地址不允许包含非空 # 锚点片段。"
    if parsed.username is not None or parsed.password is not None:
        return False, "接口地址不允许包含内嵌账号密码。"
    if "\\" in (parsed.netloc or ""):
        return False, "接口地址主机部分包含非法反斜杠。"
    if port == 0:
        return False, "接口地址不允许使用端口 0。"
    norm_host, host_ok, host_err = _normalize_host_nfkc_for_security(parsed.hostname or "")
    if not host_ok:
        return False, host_err
    if norm_host in (".local", ".ts.net") or norm_host.startswith("."):
        return False, "接口地址主机名不合法。"
    if _is_blocked_metadata_host(norm_host):
        return False, "已拦截指向云平台内部元数据地址的请求。"
    if _has_ambiguous_leading_zero_ipv4(norm_host):
        return False, "接口地址包含存在歧义的前导零 IP 写法，已拦截。"
    if _is_localhost_name(norm_host):
        if allow_loopback:
            return True, ""
        return False, "已拦截指向本机回环地址（localhost）的请求。"
    literal_ip = _parse_literal_ip_strict(norm_host)
    if literal_ip is not None:
        if not _is_ip_allowed(literal_ip, allow_loopback=allow_loopback, allow_private_lan=allow_private_lan):
            return False, "接口地址未通过安全校验（指向受禁的内网、回环、元数据或保留网段，已拦截）。"
    return True, ""


def resolve_url_safety(
    url: str,
    *,
    allow_loopback: bool = False,
    allow_private_lan: bool = False,
    getaddrinfo_fn: Callable[..., Any] | None = None,
) -> UrlResolutionResult:
    """Resolve URL host and classify as ALLOWED_IPS / FAKE_IP_PROXY_ONLY / DNS_FAILED / BLOCKED."""
    ok, reason = validate_target_url(url, allow_loopback=allow_loopback, allow_private_lan=allow_private_lan)
    if not ok:
        return UrlResolutionResult(status="BLOCKED", reason=reason)
    parsed = urllib.parse.urlsplit(url)
    norm_host, _, _ = _normalize_host_nfkc_for_security(parsed.hostname or "")
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)

    if _is_localhost_name(norm_host):
        return UrlResolutionResult(status="ALLOWED_IPS", ips=["127.0.0.1"])

    literal_ip = _parse_literal_ip_strict(norm_host)
    if literal_ip is not None:
        return UrlResolutionResult(status="ALLOWED_IPS", ips=[str(literal_ip)])

    resolver = getaddrinfo_fn if getaddrinfo_fn is not None else socket.getaddrinfo
    try:
        infos = resolver(norm_host, port, type=socket.SOCK_STREAM)
    except (OSError, ValueError):
        return UrlResolutionResult(status="DNS_FAILED", reason="域名解析失败。")
    if not infos:
        return UrlResolutionResult(status="DNS_FAILED", reason="域名未返回可用解析结果。")

    v4_list: list[str] = []
    v6_list: list[str] = []
    all_fake_ip = True
    for info in infos:
        ip_str = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            return UrlResolutionResult(status="BLOCKED", reason="域名解析返回非法 IP。")
        unwrapped = _unwrap_ipv4_embedded(ip_obj)
        if isinstance(unwrapped, ipaddress.IPv4Address) and unwrapped in _FAKE_IP_V4:
            continue
        all_fake_ip = False
        if not _is_ip_allowed(ip_obj, allow_loopback=allow_loopback, allow_private_lan=allow_private_lan):
            return UrlResolutionResult(status="BLOCKED", reason="域名解析到受禁的内网、回环或元数据地址，已拦截。")
        if isinstance(ip_obj, ipaddress.IPv4Address):
            if ip_str not in v4_list:
                v4_list.append(ip_str)
        else:
            if ip_str not in v6_list:
                v6_list.append(ip_str)
    if all_fake_ip:
        return UrlResolutionResult(
            status="FAKE_IP_PROXY_ONLY",
            reason="检测到代理虚拟网卡 Fake-IP（198.18.0.0/15），仅允许经代理转发。",
        )
    return UrlResolutionResult(status="ALLOWED_IPS", ips=v4_list + v6_list)


def resolve_safe_public_ips(
    url: str,
    *,
    allow_loopback: bool = False,
    allow_private_lan: bool = False,
    getaddrinfo_fn: Callable[..., Any] | None = None,
) -> list[str]:
    """Resolve DNS and return validated IPs sorted IPv4-first (rejecting metadata/private/Fake-IP unless allowed)."""
    res = resolve_url_safety(
        url,
        allow_loopback=allow_loopback,
        allow_private_lan=allow_private_lan,
        getaddrinfo_fn=getaddrinfo_fn,
    )
    if res.status == "ALLOWED_IPS":
        return res.ips
    return []


_ORIG_RESOLVE_SAFE_PUBLIC_IPS = resolve_safe_public_ips


def _call_ip_resolver_compat(
    resolver_fn: Callable[..., list[str]],
    url: str,
    *,
    allow_loopback: bool = False,
    allow_private_lan: bool = False,
) -> list[str]:
    import inspect

    try:
        params = inspect.signature(resolver_fn).parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kw: dict[str, Any] = {}
        if accepts_var_kw or "allow_loopback" in params:
            kw["allow_loopback"] = allow_loopback
        if accepts_var_kw or "allow_private_lan" in params:
            kw["allow_private_lan"] = allow_private_lan
        return resolver_fn(url, **kw)
    except (TypeError, ValueError):
        return resolver_fn(url, allow_loopback=allow_loopback)


def resolve_request_targets(
    url: str,
    *,
    allow_loopback: bool = False,
    allow_private_lan: bool = False,
    getaddrinfo_fn: Callable[..., Any] | None = None,
    ip_resolver: Callable[..., list[str]] | None = None,
) -> tuple[bool, list[str], str]:
    """Decide `(use_proxy, candidate_ips, block_reason)` with single DNS lookup (no TOCTOU) & strict SSRF gate."""
    ok, reason = validate_target_url(url, allow_loopback=allow_loopback, allow_private_lan=allow_private_lan)
    if not ok:
        return False, [], reason
    use_proxy = should_use_proxy(url)

    # Support custom ip_resolver or test patches on resolve_safe_public_ips without double-DNS on normal path
    if getaddrinfo_fn is None and (
        ip_resolver is not None or resolve_safe_public_ips is not _ORIG_RESOLVE_SAFE_PUBLIC_IPS
    ):
        resolver_fn = ip_resolver if ip_resolver is not None else resolve_safe_public_ips
        direct_ips = _call_ip_resolver_compat(
            resolver_fn,
            url,
            allow_loopback=allow_loopback,
            allow_private_lan=allow_private_lan,
        )
        if direct_ips:
            return use_proxy, direct_ips, ""

    # Single DNS resolution eliminates double-DNS latency and TOCTOU flipping
    res = resolve_url_safety(
        url,
        allow_loopback=allow_loopback,
        allow_private_lan=allow_private_lan,
        getaddrinfo_fn=getaddrinfo_fn,
    )
    if res.status == "BLOCKED":
        return False, [], res.reason or "云端接口地址未通过安全校验（已拦截非法或内网地址）。"
    if res.status == "FAKE_IP_PROXY_ONLY":
        if use_proxy:
            return True, [""], ""
        return False, [], res.reason or "检测到 Fake-IP 且未配置代理。"
    if res.status == "DNS_FAILED":
        # Never blindly treat DNS_FAILED as safe to forward through a proxy
        return False, [], res.reason or "域名解析失败。"
    return use_proxy, res.ips, ""


def is_loopback_host(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
        raw_host = parsed.hostname or ""
    except ValueError:
        return False
    norm_host, ok, _ = _normalize_host_nfkc_for_security(raw_host)
    if not ok or not norm_host:
        return False
    if _is_localhost_name(norm_host):
        return True
    ip_obj = _parse_literal_ip_strict(norm_host)
    if ip_obj is None:
        return False
    return bool(_unwrap_ipv4_embedded(ip_obj).is_loopback)


def normalized_origin_key(url: str) -> tuple[str, str, int]:
    """Normalize `(scheme, hostname, effective_port)` so explicit `:443`/`:80`/trailing `.` match default origins."""
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = _normalize_hostname(parsed.hostname or "")
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None:
        port = 443 if scheme == "https" else (80 if scheme == "http" else 0)
    return (scheme, host, port)


def strip_sensitive_headers(
    headers: dict[str, str] | None,
    *,
    keep_headers: tuple[str, ...] = (),
) -> dict[str, str]:
    """Case-insensitively drop all known auth/secret/origin/referer headers except those in `keep_headers`."""
    if not headers:
        return {}
    keep_low = {h.lower() for h in keep_headers}
    out: dict[str, str] = {}
    for k, v in headers.items():
        kl = str(k).lower()
        if kl in keep_low:
            out[k] = v
            continue
        if kl in SENSITIVE_HEADERS_LOWER or kl.endswith(_SENSITIVE_HEADER_SUFFIXES):
            continue
        out[k] = v
    return out


def normalize_cloud_url(
    raw_url: str,
    *,
    exact_url: bool = False,
    strip_admin_suffix: bool = True,
) -> tuple[str, bool]:
    """Clean a user-pasted Base URL and return `(normalized_url, is_exact)`.

    A bare trailing `#` opts into exact-URL mode (no auto suffix appending).
    Non-empty fragments (`#something`) are preserved so validators can reject them.
    """
    clean = (raw_url or "").strip()
    if not clean:
        return "", bool(exact_url)

    if "://" in clean:
        scheme, rest = clean.split("://", 1)
        clean = f"{scheme.lower()}://{rest}"

    is_exact = bool(exact_url)
    if clean.endswith("#"):
        is_exact = True
        clean = clean[:-1]

    try:
        parsed = urllib.parse.urlsplit(clean)
    except ValueError:
        return clean.rstrip("/"), is_exact

    if parsed.fragment:
        return clean.rstrip("/"), is_exact

    scheme = parsed.scheme.lower()
    netloc = parsed.netloc
    path = parsed.path or ""
    if not is_exact:
        path = re.sub(r"/{2,}", "/", path)
        path = path.rstrip("/")
        if strip_admin_suffix and path:
            low_path = path.lower()
            for suffix in _ADMIN_PATH_SUFFIXES:
                if low_path.endswith(suffix):
                    path = path[: -len(suffix)].rstrip("/")
                    break
        # Deduplicate repeated version segments (`/v1/v1`, `/v1beta/v1beta`, `/api/v1/api/v1`, ...)
        path = re.sub(
            r"(/(?:api/)?v\d+(?:(?:alpha|beta)\d*)?)(?:\1)+(?=/|$)",
            r"\1",
            path,
            flags=re.IGNORECASE,
        )
    else:
        path = path.rstrip("/")

    norm = urllib.parse.urlunsplit((scheme, netloc, path, parsed.query, ""))
    return norm, is_exact


def build_endpoint_url(
    base_url: str,
    endpoint_suffix: str,
    *,
    exact_url: bool = False,
    protocol: str = "",
    model: str = "",
    mode: str = "image",
) -> str:
    """Safely join `base_url` and `endpoint_suffix`, preventing duplicate/mismatched version prefixes."""
    del model, mode  # reserved for callers passing unified preview parameters
    norm_base, is_exact = normalize_cloud_url(base_url, exact_url=exact_url)
    if not norm_base:
        return ""
    if is_exact:
        return norm_base

    suffix = (endpoint_suffix or "").strip()
    if not suffix:
        return norm_base
    if not suffix.startswith("/"):
        suffix = "/" + suffix

    parts = urllib.parse.urlsplit(norm_base)
    host_low = _normalize_hostname(parts.hostname or "")
    base_path = re.sub(r"/{2,}", "/", parts.path).rstrip("/")
    low_base = base_path.lower()
    low_suf = suffix.lower()
    proto_low = (protocol or "").strip().lower()

    # Google official Gemini `/v1beta` using OpenAI-compatible protocol requires `/openai` segment
    is_openai_target = (low_suf in _OPENAI_COMPAT_SUFFIXES) or (
        proto_low in ("openai_chat", "openai_generations", "openai_edits")
    )
    if (
        host_low == "generativelanguage.googleapis.com"
        and re.search(r"/v1beta$", low_base)
        and "/openai" not in low_base
        and is_openai_target
    ):
        base_path = f"{base_path}/openai"
        low_base = base_path.lower()

    # If base already ends with the full endpoint suffix, keep as-is
    if low_base.endswith(low_suf):
        final_path = base_path
    else:
        ver_match = re.match(r"^((?:/api)?/v\d+(?:(?:alpha|beta)\d*)?)(/.*)$", suffix, flags=re.IGNORECASE)
        if ver_match:
            ver_prefix, rest_suf = ver_match.group(1), ver_match.group(2)
            low_ver = ver_prefix.lower()
            if low_base.endswith(low_ver):
                final_path = f"{base_path}{rest_suf}"
            elif low_ver in ("/v1beta", "/api/v1") and re.search(r"/v1$", low_base):
                # Avoid `/v1/v1beta/...` or `/v1/api/v1/...` when switching protocol prefixes
                final_path = f"{base_path[:-3]}{suffix}"
            elif low_ver == "/v1" and _VERSION_SEG_RE.search(low_base):
                # Avoid appending redundant `/v1` when base already contains a version segment (e.g. CF AI Gateway)
                final_path = f"{base_path}{rest_suf}"
            elif re.match(r"^/v\d+(?:(?:alpha|beta)\d*)?$", low_ver) and re.search(r"/v\d+(?:(?:alpha|beta)\d*)?$", low_base):
                # Same-tier trailing version mismatch: keep explicit base version only when suffix starts with same prefix
                final_path = f"{base_path}{rest_suf}"
            else:
                final_path = f"{base_path}{suffix}"
        else:
            final_path = f"{base_path}{suffix}"

    final_path = re.sub(r"/{2,}", "/", final_path)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, final_path, parts.query, ""))


def preview_endpoint_url(
    base_url: str,
    endpoint_suffix: str,
    *,
    exact_url: bool = False,
    protocol: str = "",
    model: str = "",
    mode: str = "image",
) -> str:
    """Single source of truth URL preview helper delegating directly to `build_endpoint_url`."""
    return build_endpoint_url(
        base_url,
        endpoint_suffix,
        exact_url=exact_url,
        protocol=protocol,
        model=model,
        mode=mode,
    )


def split_key_pool(api_key: str, key_pool_mode: str = "client_rotate") -> list[str]:
    """Split multi-key pools supporting escapes (`\\,`), newlines, ASCII/CN commas, semicolons & order-preserving dedup."""
    raw = (api_key or "").strip()
    if not raw:
        return []
    if (key_pool_mode or "client_rotate").strip().lower() == "raw_passthrough":
        return [raw]

    tokens: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(raw)
    seps = {",", "，", ";", "；", "\r", "\n"}
    escapable = {"\\", ",", "，", ";", "；"}
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n and raw[i + 1] in escapable:
            buf.append(raw[i + 1])
            i += 2
            continue
        if ch in seps:
            if buf:
                tokens.append("".join(buf))
                buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if buf:
        tokens.append("".join(buf))

    seen: set[str] = set()
    out: list[str] = []
    for tok in tokens:
        clean = tok.strip()
        if not clean:
            continue
        # Drop pure punctuation/separator artifacts
        if all(ch in ",，;； \t\r\n" for ch in clean):
            continue
        if clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def _b64url_nopad(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def generate_kling_jwt(ak_sk: str, *, ttl_sec: int = 1800, clock_skew_sec: int = 60) -> str:
    """Sign a Kling HS256 JWT using Python stdlib (`AK|SK` or `AK:SK`), absorbing clock skew."""
    raw = (ak_sk or "").strip()
    sep = "|" if "|" in raw else (":" if ":" in raw else "")
    if not sep:
        raise ValueError("可灵原生 AK/SK 请按 AccessKey|SecretKey 格式填写。")
    ak, sk = raw.split(sep, 1)
    ak, sk = ak.strip(), sk.strip()
    if not ak or not sk:
        raise ValueError("可灵 AK 或 SK 不能为空。")
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "iss": ak,
        "exp": now + max(60, int(ttl_sec)),
        "nbf": now - max(0, int(clock_skew_sec)),
    }
    h_b64 = _b64url_nopad(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64url_nopad(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    sig = hmac.new(sk.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{h_b64}.{p_b64}.{_b64url_nopad(sig)}"


def sign_liblib_query(
    uri: str,
    access_key: str,
    secret_key: str,
    *,
    timestamp_ms: int | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    """Compute LiblibAI OpenAPI HMAC-SHA1 query signature (strips query string, URL-safe Base64 without `=`)."""
    raw_uri = (uri or "").strip()
    clean_uri = urllib.parse.urlsplit(raw_uri).path.strip()
    if not clean_uri.startswith("/"):
        clean_uri = "/" + clean_uri
    ts = str(int(timestamp_ms if timestamp_ms is not None else time.time() * 1000))
    sig_nonce = (nonce or uuid.uuid4().hex).strip()
    content = f"{clean_uri}&{ts}&{sig_nonce}".encode("utf-8")
    digest = hmac.new(secret_key.encode("utf-8"), content, hashlib.sha1).digest()
    signature = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return {
        "AccessKey": access_key.strip(),
        "Signature": signature,
        "Timestamp": ts,
        "SignatureNonce": sig_nonce,
    }


def resolve_cloud_image_protocol(api_base: str, model: str = "", protocol: str = "auto") -> str:
    """Single source of truth for resolving cloud image protocol from explicit setting, URL, and model."""
    p = (protocol or "auto").strip().lower()
    if p and p != "auto":
        return p
    base_clean = (api_base or "").strip()
    base_low = base_clean.lower()
    model_low = (model or "").strip().lower()
    # Handle bare host/path URLs lacking scheme (e.g. `api.siliconflow.cn/v1`)
    parse_target = base_low
    if parse_target and "://" not in parse_target:
        first_seg = parse_target.split("/", 1)[0]
        if "." in first_seg or ":" in first_seg or first_seg == "localhost":
            parse_target = f"https://{parse_target}"
    parsed = urllib.parse.urlsplit(parse_target) if "://" in parse_target else None
    host_low = _normalize_hostname(parsed.hostname or "") if parsed else ""
    path_low = (parsed.path or "") if parsed else ""
    port = None
    if parsed is not None:
        try:
            port = parsed.port
        except ValueError:
            port = None

    has_v1_seg = bool(re.search(r"/v1(?=/|$)", path_low))
    has_v1beta_seg = bool(re.search(r"/v1beta(?=/|$)", path_low))
    is_gemini_image_model = ("nano-banana" in model_low) or ("gemini" in model_low and "image" in model_low)

    path_trim = path_low.rstrip("/")

    # 1. Official dedicated provider hosts take precedence over generic path suffixes
    #    (non-compatible-mode DashScope stays native; compatible-mode routes below).
    if host_low == "bfl.ai" or host_low.endswith(".bfl.ai"):
        return "bfl_flux"
    if host_low == "fal.run" or host_low.endswith(".fal.run") or host_low == "fal.ai" or host_low.endswith(".fal.ai"):
        return "fal_queue"
    if host_low == "pollinations.ai" or host_low.endswith(".pollinations.ai"):
        return "pollinations"
    if host_low == "openrouter.ai" or host_low.endswith(".openrouter.ai"):
        return "openai_chat"
    if (
        (
            host_low in ("dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com", "maas.qianwenaiapi.com")
            or host_low.endswith(".maas.aliyuncs.com")
        )
        and "/compatible-mode" not in path_low
    ):
        return "dashscope_image"

    # 2. OpenAI compatible-mode endpoints: honor explicit path suffixes first, then model heuristics
    if "/compatible-mode" in path_low:
        if path_trim.endswith("/chat/completions"):
            return "openai_chat"
        if path_trim.endswith("/images/generations"):
            return "openai_generations"
        if path_trim.endswith("/images/edits"):
            return "openai_edits"
        return (
            "openai_edits"
            if ("edit" in model_low or "image-1" in model_low or "gpt-image" in model_low)
            else "openai_generations"
        )

    # 3. Explicit endpoint suffixes on general relays
    if path_trim.endswith("/chat/completions"):
        return "openai_chat"
    if path_trim.endswith("/images/generations"):
        return "openai_generations"
    if path_trim.endswith("/images/edits"):
        return "openai_edits"
    # 4. ComfyUI (:8188 or /prompt path)
    if port == 8188 or path_trim.endswith("/prompt"):
        return "comfyui"
    # 5. SiliconFlow -> OpenAI generations
    if (
        host_low in ("siliconflow.cn", "siliconflow.com")
        or host_low.endswith(".siliconflow.cn")
        or host_low.endswith(".siliconflow.com")
    ):
        return "openai_generations"
    # 6. Volcengine Ark / BytePlus -> OpenAI generations (strict domain boundary; no bare `ark.*`)
    if (
        host_low == "volces.com"
        or host_low.endswith(".volces.com")
        or host_low == "bytepluses.com"
        or host_low.endswith(".bytepluses.com")
    ):
        return "openai_generations"
    # 10. Zhipu BigModel -> OpenAI generations
    if host_low == "open.bigmodel.cn":
        return "openai_generations"
    # 11. Official Google Gemini endpoint (respect /openai compat path and imagen model)
    if host_low == "generativelanguage.googleapis.com":
        if "/openai" in path_low:
            return "openai_chat" if is_gemini_image_model else "openai_generations"
        if "imagen" in model_low:
            return "openai_generations"
        return "gemini_native"
    # 12. Gemini reverse proxies using `/v1beta` (must NOT be misclassified as `/v1`)
    if has_v1beta_seg and "/openai" not in path_low:
        return "gemini_native"
    # 13. Non-relay `flux-kontext` fallback to BFL (never preempt `/v1` relays or OpenAI/Fal hosts)
    if (
        "flux-kontext" in model_low
        and not has_v1_seg
        and "fal" not in host_low
        and "openai" not in host_low
        and "siliconflow" not in host_low
        and "openrouter" not in host_low
        and "aihubmix" not in host_low
    ):
        return "bfl_flux"
    # 14. Relay / model-based routing
    if is_gemini_image_model:
        return "openai_chat" if has_v1_seg else "gemini_native"
    if any(k in model_low for k in ("seedream", "kolors", "imagen", "dall-e-3", "cogview", "flux-kontext", "wanx")):
        return "openai_generations"
    if "dall-e-2" in model_low or "gpt-image" in model_low or "qwen-image" in model_low:
        return "openai_edits"
    return "openai_edits"


def resolve_default_auth_mode(protocol: str, api_base: str = "", auth_mode: str = "auto") -> str:
    """Resolve effective auth mode (`auto` -> protocol-appropriate default)."""
    am = (auth_mode or "auto").strip().lower()
    if am and am != "auto":
        return am
    eff = resolve_cloud_image_protocol(api_base, "", protocol)
    if eff in ("pollinations", "comfyui"):
        return "none"
    if eff == "gemini_native":
        return "x_goog_api_key"
    if eff == "bfl_flux":
        return "x_key"
    if eff == "fal_queue":
        return "key"
    return "bearer"


URL_SECRET_QUERY_KEYS: frozenset[str] = frozenset(
    {"key", "api_key", "apikey", "token", "access_token", "sig", "signature"}
)
QUERY_CREDENTIAL_KEYS: frozenset[str] = frozenset({"key", "api_key", "apikey"})


def extract_url_query_secrets(*urls: str) -> tuple[list[str], bool]:
    """Return `(secret_values, has_credential_query_key)` across given URLs.

    Masked placeholders (`***` / `****...`) and blank values are NOT treated as
    valid credentials.
    """
    secrets: list[str] = []
    has_cred_key = False
    for raw_u in urls:
        clean = (raw_u or "").strip()
        if not clean or "?" not in clean:
            continue
        try:
            parts = urllib.parse.urlsplit(clean)
            for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=False):
                kl = k.lower()
                if kl in URL_SECRET_QUERY_KEYS and v:
                    val = v.strip()
                    if not val:
                        continue
                    if val != "***" and not val.startswith("****"):
                        secrets.append(val)
                        if kl in QUERY_CREDENTIAL_KEYS:
                            has_cred_key = True
        except ValueError:
            continue
    return list(dict.fromkeys(secrets)), has_cred_key


def is_cloud_key_optional(
    api_base: str = "",
    model: str = "",
    protocol: str = "auto",
    auth_mode: str = "auto",
) -> bool:
    """Single source of truth: True when cloud image channel can operate without a separate API key."""
    eff_auth = (auth_mode or "auto").strip().lower()
    if eff_auth == "none":
        return True
    eff_proto = resolve_cloud_image_protocol(api_base, model, protocol)
    if eff_proto in ("pollinations", "comfyui"):
        return True
    if api_base and extract_url_query_secrets(api_base)[1]:
        return True
    return False


def is_video_key_optional(auth_mode: str = "auto", api_base: str = "") -> bool:
    """Single source of truth: True when cloud video channel disables auth or carries a valid URL query key."""
    if (auth_mode or "auto").strip().lower() == "none":
        return True
    if api_base and extract_url_query_secrets(api_base)[1]:
        return True
    return False


def build_auth_headers_and_params(
    api_key: str,
    *,
    auth_mode: str = "bearer",
    model: str = "",
    extra_headers: dict[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Build `(headers, query_params)` across all surveyed auth dialects (case-insensitive override)."""
    headers: dict[str, str] = {"User-Agent": DEFAULT_USER_AGENT}
    params: dict[str, str] = {}
    key = (api_key or "").strip()
    mode = (auth_mode or "bearer").strip().lower()

    if key:
        if mode in ("bearer", "auto"):
            headers["Authorization"] = f"Bearer {key}"
        elif mode == "raw":
            headers["Authorization"] = key
        elif mode == "key":
            headers["Authorization"] = f"Key {key}"
        elif mode == "token":
            headers["Authorization"] = f"Token {key}"
        elif mode == "appcode":
            headers["Authorization"] = f"APPCODE {key}"
        elif mode == "x_api_key":
            headers["X-API-Key"] = key
        elif mode == "api_key":
            headers["api-key"] = key
        elif mode == "apikey":
            headers["apikey"] = key
        elif mode == "x_goog_api_key":
            headers["x-goog-api-key"] = key
        elif mode == "x_key":
            headers["x-key"] = key
        elif mode == "mj_secret":
            headers["mj-api-secret"] = key
        elif mode == "query_key":
            params["key"] = key
        elif mode == "kling_jwt":
            jwt_tok = generate_kling_jwt(key) if ("|" in key or ":" in key) else key
            headers["Authorization"] = f"Bearer {jwt_tok}"
        elif mode == "pruna_model":
            headers["apikey"] = key
            if model:
                headers["Model"] = model.strip()
        elif mode == "cashu":
            headers["X-Cashu"] = key
        elif mode == "none":
            pass
        else:
            headers["Authorization"] = f"Bearer {key}"

    if mode == "pruna_model" and model and "Model" not in headers:
        headers["Model"] = model.strip()
    if extra_headers:
        for ek, ev in extra_headers.items():
            ek_low = str(ek).lower()
            for existing_k in [k for k in list(headers.keys()) if k.lower() == ek_low]:
                del headers[existing_k]
            headers[ek] = ev
    return headers, params


def apply_tunnel_headers(
    url: str,
    headers: dict[str, str] | None,
    *,
    cf_access_id: str = "",
    cf_access_secret: str = "",
    allowed_origins: set[str] | set[tuple[str, str, int]] | list[str] | tuple[str, ...] | None = None,
    allow_cf_access_env: bool = False,
) -> dict[str, str]:
    """Attach tunnel anti-interstitial headers and origin-scoped Cloudflare Access credentials."""
    out = dict(headers) if headers else {}
    host = _normalize_hostname(urllib.parse.urlsplit(url).hostname or "")
    if host.endswith(".ngrok-free.app") or host.endswith(".ngrok.io") or host.endswith(".ngrok-free.dev"):
        out.setdefault("ngrok-skip-browser-warning", "true")
    if host.endswith(".loca.lt"):
        out.setdefault("bypass-tunnel-reminder", "true")

    # Explicit args attach directly; env vars ONLY attach when caller opted in and origin matches!
    exp_id = (cf_access_id or "").strip()
    exp_sec = (cf_access_secret or "").strip()
    if exp_id and exp_sec:
        origin_ok = True
        if allowed_origins is not None:
            cur_origin = normalized_origin_key(url)
            allowed_norm = {
                (item if isinstance(item, tuple) else normalized_origin_key(str(item)))
                for item in allowed_origins
                if item
            }
            origin_ok = cur_origin in allowed_norm
        if origin_ok:
            out.setdefault("CF-Access-Client-Id", exp_id)
            out.setdefault("CF-Access-Client-Secret", exp_sec)
        return out

    if allow_cf_access_env or allowed_origins is not None:
        origin_ok = False
        if allowed_origins is not None:
            cur_origin = normalized_origin_key(url)
            allowed_norm = {
                (item if isinstance(item, tuple) else normalized_origin_key(str(item)))
                for item in allowed_origins
                if item
            }
            origin_ok = cur_origin in allowed_norm
        elif allow_cf_access_env:
            env_origins_raw = (os.environ.get("NAIWA_CF_ACCESS_ALLOWED_ORIGINS") or "").strip()
            if env_origins_raw:
                cur_origin = normalized_origin_key(url)
                allowed_norm = {
                    normalized_origin_key(part.strip())
                    for part in re.split(r"[,;\s]+", env_origins_raw)
                    if part.strip()
                }
                origin_ok = cur_origin in allowed_norm
            else:
                origin_ok = False
        if origin_ok:
            env_id = (os.environ.get("NAIWA_CF_ACCESS_CLIENT_ID") or "").strip()
            env_sec = (os.environ.get("NAIWA_CF_ACCESS_CLIENT_SECRET") or "").strip()
            if env_id and env_sec:
                out.setdefault("CF-Access-Client-Id", env_id)
                out.setdefault("CF-Access-Client-Secret", env_sec)
    return out


def _force_abort_socket(sock: Any) -> None:
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass
    # On Windows, http.client's makefile wrapper retains _io_refs so close() alone may not unblock recv()
    try:
        if hasattr(sock, "fileno") and sock.fileno() != -1 and hasattr(sock, "_real_close"):
            sock._real_close()
    except Exception:
        pass


class _CancelHub:
    """Single shared daemon watcher avoiding per-request watcher thread creation and 50ms exit delay."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._entries: dict[int, tuple[threading.Event, Callable[[], None]]] = {}
        self._next_id = 1
        self._thread: threading.Thread | None = None

    def register(self, cancel_event: threading.Event, callback: Callable[[], None]) -> int:
        with self._cond:
            eid = self._next_id
            self._next_id += 1
            self._entries[eid] = (cancel_event, callback)
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="naiwa-http-cancel-hub", daemon=True)
                self._thread.start()
            self._cond.notify()
            return eid

    def unregister(self, eid: int) -> None:
        with self._cond:
            self._entries.pop(eid, None)

    def _run(self) -> None:
        while True:
            callbacks: list[Callable[[], None]] = []
            with self._cond:
                while not self._entries:
                    self._cond.wait()
                for eid in list(self._entries.keys()):
                    ev, cb = self._entries[eid]
                    if ev.is_set():
                        callbacks.append(cb)
                        self._entries.pop(eid, None)
            for cb in callbacks:
                try:
                    cb()
                except Exception:
                    pass
            with self._cond:
                if self._entries:
                    self._cond.wait(timeout=0.015)


_CANCEL_HUB = _CancelHub()


class CancellableRequestScope:
    """Watches a `threading.Event` via shared hub and closes active sockets/responses immediately on cancel."""

    def __init__(self, cancel_event: threading.Event | None) -> None:
        self._cancel_event = cancel_event
        self._lock = threading.Lock()
        self._active_resp: requests.Response | None = None
        self._active_abort_cb: Callable[[], None] | None = None
        self._hub_id: int | None = None

    def attach_response(self, resp: requests.Response) -> None:
        with self._lock:
            self._active_resp = resp
            cancelled = bool(self._cancel_event and self._cancel_event.is_set())
        if cancelled:
            self._force_close(resp)

    def attach_aborter(self, abort_cb: Callable[[], None]) -> None:
        with self._lock:
            self._active_abort_cb = abort_cb
            cancelled = bool(self._cancel_event and self._cancel_event.is_set())
        if cancelled:
            abort_cb()

    def _on_cancel(self) -> None:
        with self._lock:
            resp = self._active_resp
            abort_cb = self._active_abort_cb
        if abort_cb is not None:
            try:
                abort_cb()
            except Exception:
                pass
        if resp is not None:
            self._force_close(resp)

    @staticmethod
    def _force_close(resp: requests.Response) -> None:
        try:
            raw = getattr(resp, "raw", None)
            if raw is not None:
                conn = getattr(raw, "_connection", None)
                if conn is not None:
                    _force_abort_socket(getattr(conn, "sock", None))
                fp = getattr(raw, "_fp", None)
                sock = getattr(getattr(fp, "fp", None), "raw", None)
                if sock is not None and hasattr(sock, "_sock"):
                    _force_abort_socket(sock._sock)
                raw.close()
        except Exception:
            pass
        try:
            resp.close()
        except Exception:
            pass

    def __enter__(self) -> "CancellableRequestScope":
        if self._cancel_event is not None:
            if self._cancel_event.is_set():
                return self
            self._hub_id = _CANCEL_HUB.register(self._cancel_event, self._on_cancel)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._hub_id is not None:
            _CANCEL_HUB.unregister(self._hub_id)
            self._hub_id = None


class PinnedIPAdapter(HTTPAdapter):
    """HTTPAdapter pinning TLS SNI (for domain names only per RFC 6066) and hostname verification to `orig_host`."""

    def __init__(self, orig_host: str, is_https: bool, **kwargs: Any) -> None:
        self._orig_host = orig_host
        self._is_https = is_https
        kwargs.setdefault("pool_connections", 8)
        kwargs.setdefault("pool_maxsize", 16)
        super().__init__(**kwargs)

    def init_poolmanager(self, connections: int, maxsize: int, block: bool = False, **pool_kwargs: Any) -> None:
        if self._is_https:
            pool_kwargs["assert_hostname"] = self._orig_host
            # RFC 6066: never send an IP literal in TLS SNI, while keeping assert_hostname strict
            if _parse_literal_ip_strict(self._orig_host) is None:
                pool_kwargs["server_hostname"] = self._orig_host
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)


class _SocketTracker:
    """Tracks live sockets created by an isolated Session so cancellation can abort blocked recv/connect."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._socks: list[Any] = []

    def add(self, sock: Any) -> None:
        if sock is None:
            return
        with self._lock:
            self._socks.append(sock)

    def abort_all(self) -> None:
        with self._lock:
            socks = list(self._socks)
            self._socks.clear()
        for s in socks:
            _force_abort_socket(s)


def _make_tracking_adapter(
    tracker: _SocketTracker,
    *,
    orig_host: str = "",
    is_https: bool = False,
) -> HTTPAdapter:
    class _TrackHTTPConn(_urllib3_conn.HTTPConnection):
        def connect(self) -> None:
            super().connect()
            tracker.add(self.sock)

    class _TrackHTTPSConn(_urllib3_conn.HTTPSConnection):
        def connect(self) -> None:
            super().connect()
            tracker.add(self.sock)

    class _TrackHTTPPool(HTTPConnectionPool):
        ConnectionCls = _TrackHTTPConn

    class _TrackHTTPSPool(HTTPSConnectionPool):
        ConnectionCls = _TrackHTTPSConn

    base_cls = PinnedIPAdapter if orig_host else HTTPAdapter

    class _TrackingAdapter(base_cls):  # type: ignore[valid-type,misc]
        def _patch_pool_classes(self, manager: Any) -> None:
            if manager is None:
                return
            pcs = dict(manager.pool_classes_by_scheme)
            pcs["http"] = _TrackHTTPPool
            pcs["https"] = _TrackHTTPSPool
            manager.pool_classes_by_scheme = pcs

        def init_poolmanager(self, connections: int, maxsize: int, block: bool = False, **kw: Any) -> None:
            super().init_poolmanager(connections, maxsize, block=block, **kw)
            self._patch_pool_classes(self.poolmanager)

        def proxy_manager_for(self, proxy: Any, **proxy_kwargs: Any) -> Any:
            pm = super().proxy_manager_for(proxy, **proxy_kwargs)
            self._patch_pool_classes(pm)
            return pm

    if orig_host:
        return _TrackingAdapter(orig_host, is_https=is_https, pool_connections=4, pool_maxsize=4)
    return _TrackingAdapter(pool_connections=4, pool_maxsize=4)


def prepare_pinned_url_and_headers(
    url: str,
    pinned_ip: str,
    headers: dict[str, str] | None,
) -> tuple[str, str, bool, dict[str, str]]:
    parsed = urllib.parse.urlsplit(url)
    orig_host = (parsed.hostname or "").strip()
    is_https = parsed.scheme.lower() == "https"
    default_port = 443 if is_https else 80
    try:
        port = parsed.port
    except ValueError:
        port = None
    host_fmt = f"[{orig_host}]" if ":" in orig_host and not orig_host.startswith("[") else orig_host
    host_header = f"{host_fmt}:{port}" if (port is not None and port != default_port) else host_fmt
    ip_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    pinned_netloc = f"{ip_host}:{port}" if port is not None else ip_host
    pinned_url = urllib.parse.urlunsplit((parsed.scheme, pinned_netloc, parsed.path, parsed.query, ""))
    merged_headers = {k: v for k, v in (headers or {}).items() if k.lower() != "host"}
    merged_headers["Host"] = host_header
    return pinned_url, orig_host, is_https, merged_headers


def _close_session_safely(sess: requests.Session | None) -> None:
    if sess is None:
        return
    try:
        for adapter in list(sess.adapters.values()):
            pms = getattr(adapter, "proxy_manager", None)
            if isinstance(pms, dict):
                for pm in list(pms.values()):
                    try:
                        pm.clear()
                    except Exception:
                        pass
                pms.clear()
    except Exception:
        pass
    try:
        sess.close()
    except Exception:
        pass


def _get_thread_session(
    *,
    key: str,
    orig_host: str = "",
    is_https: bool = False,
    trust_env: bool = False,
    proxy_fingerprint: str = "",
) -> requests.Session:
    pool = getattr(_THREAD_LOCAL, "sessions", None)
    if not isinstance(pool, OrderedDict):
        pool = OrderedDict(pool or {})
        setattr(_THREAD_LOCAL, "sessions", pool)
    fp_map: dict[str, str] = getattr(_THREAD_LOCAL, "proxy_fps", None)
    if not isinstance(fp_map, dict):
        fp_map = {}
        setattr(_THREAD_LOCAL, "proxy_fps", fp_map)

    sess = pool.get(key)
    # Reconcile pooled proxy sessions whenever effective proxy configuration changes
    if sess is not None and proxy_fingerprint and fp_map.get(key, "") != proxy_fingerprint:
        pool.pop(key, None)
        fp_map.pop(key, None)
        _close_session_safely(sess)
        sess = None

    if sess is not None:
        _disable_session_cookies(sess)
        pool.move_to_end(key)
        return sess
    while len(pool) >= _MAX_THREAD_SESSIONS:
        old_k, old_s = pool.popitem(last=False)
        fp_map.pop(old_k, None)
        _close_session_safely(old_s)
    sess = requests.Session()
    sess.trust_env = trust_env
    _disable_session_cookies(sess)
    if orig_host:
        scheme_key = "https://" if is_https else "http://"
        sess.mount(scheme_key, PinnedIPAdapter(orig_host, is_https=is_https))
    else:
        adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
    pool[key] = sess
    if proxy_fingerprint:
        fp_map[key] = proxy_fingerprint
    return sess


def reset_thread_session(key: str | None = None) -> None:
    pool: dict[str, requests.Session] | None = getattr(_THREAD_LOCAL, "sessions", None)
    fp_map: dict[str, str] | None = getattr(_THREAD_LOCAL, "proxy_fps", None)
    if not pool:
        return
    if key is None:
        for s in list(pool.values()):
            _close_session_safely(s)
        pool.clear()
        if fp_map is not None:
            fp_map.clear()
        return
    sess = pool.pop(key, None)
    if fp_map is not None:
        fp_map.pop(key, None)
    _close_session_safely(sess)


def _make_isolated_session(
    *,
    orig_host: str = "",
    is_https: bool = False,
    trust_env: bool = False,
    tracker: _SocketTracker | None = None,
) -> requests.Session:
    """Create a fresh cookie-less isolated Session (safe for cross-thread cancellable HTTP calls)."""
    sess = requests.Session()
    sess.trust_env = trust_env
    _disable_session_cookies(sess)
    if tracker is not None:
        adapter = _make_tracking_adapter(tracker, orig_host=orig_host, is_https=is_https)
        if orig_host:
            sess.mount("https://" if is_https else "http://", adapter)
        else:
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
    elif orig_host:
        scheme_key = "https://" if is_https else "http://"
        sess.mount(scheme_key, PinnedIPAdapter(orig_host, is_https=is_https))
    else:
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=4)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
    return sess


def execute_cancellable_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    proxies: dict[str, str] | None = None,
    orig_host: str = "",
    is_https: bool = False,
    cancel_event: threading.Event | None = None,
    trust_env: bool = False,
    **kwargs: Any,
) -> requests.Response:
    """Execute an HTTP request on an isolated Session with socket-level abort on `cancel_event`."""
    if cancel_event is None:
        sess = _make_isolated_session(orig_host=orig_host, is_https=is_https, trust_env=trust_env)
        try:
            return sess.request(method, url, headers=headers, proxies=proxies, **kwargs)
        finally:
            if not kwargs.get("stream"):
                _close_session_safely(sess)
    if cancel_event.is_set():
        raise InterruptedError("已取消云端请求")
    tracker = _SocketTracker()
    sess = _make_isolated_session(
        orig_host=orig_host, is_https=is_https, trust_env=trust_env, tracker=tracker
    )
    req_box: dict[str, Any] = {}
    req_done = threading.Event()
    aborted = threading.Event()

    def _abort_now() -> None:
        aborted.set()
        tracker.abort_all()
        try:
            for adapter in list(sess.adapters.values()):
                pm = getattr(adapter, "poolmanager", None)
                if pm is not None:
                    pm.clear()
                pms = getattr(adapter, "proxy_manager", None)
                if isinstance(pms, dict):
                    for p_mgr in list(pms.values()):
                        try:
                            p_mgr.clear()
                        except Exception:
                            pass
        except Exception:
            pass

    def _do_req() -> None:
        try:
            r = sess.request(method, url, headers=headers, proxies=proxies, **kwargs)
            if aborted.is_set() or cancel_event.is_set():
                CancellableRequestScope._force_close(r)
            else:
                req_box["resp"] = r
        except BaseException as exc:
            req_box["exc"] = exc
        finally:
            if aborted.is_set() or cancel_event.is_set():
                _close_session_safely(sess)
            req_done.set()

    req_th = threading.Thread(target=_do_req, name="naiwa-http-req", daemon=True)
    req_th.start()
    while not req_done.wait(timeout=0.02):
        if cancel_event.is_set():
            _abort_now()
            req_th.join(timeout=0.5)
            raise InterruptedError("已取消云端请求")
    if "exc" in req_box:
        _close_session_safely(sess)
        if cancel_event.is_set() or aborted.is_set():
            raise InterruptedError("已取消云端请求") from req_box["exc"]
        raise req_box["exc"]
    # Cancellation may land after the request thread has already finished (or was aborted
    # mid-flight by `_abort_now`), in which case `_do_req` closes the response without
    # storing it in `req_box`. Treat that as cancellation instead of raising KeyError.
    if "resp" not in req_box or cancel_event.is_set() or aborted.is_set():
        _close_session_safely(sess)
        raise InterruptedError("已取消云端请求")
    resp = req_box["resp"]
    if kwargs.get("stream"):
        # Attach cleanup hook so closing the streamed response releases the isolated session cleanly
        setattr(resp, "_naiwa_isolated_sess", sess)
    else:
        _close_session_safely(sess)
    return resp


def _set_raw_socket_timeout(resp: requests.Response, timeout_sec: float) -> None:
    try:
        raw = getattr(resp, "raw", None)
        if raw is None:
            return
        sock = None
        conn = getattr(raw, "_connection", None)
        if conn is not None:
            sock = getattr(conn, "sock", None)
        if sock is None:
            fp = getattr(raw, "_fp", None)
            inner = getattr(getattr(fp, "fp", None), "raw", None)
            sock = getattr(inner, "_sock", None)
        if sock is not None and hasattr(sock, "settimeout"):
            sock.settimeout(max(0.05, float(timeout_sec)))
    except Exception:
        pass


def _iter_raw_chunks(
    resp: requests.Response,
    *,
    chunk_size: int = 65536,
    idle_timeout: float = 60.0,
    wall_timeout: float | None = None,
    cancel_event: threading.Event | None = None,
):
    """Yield raw compressed wire chunks (`decode_content=False`) honoring idle, wall, and cancel limits."""
    start_t = time.monotonic()
    last_t = start_t
    wall_deadline = (start_t + float(wall_timeout)) if wall_timeout is not None else None
    eff_idle = max(0.05, float(idle_timeout)) if idle_timeout is not None else 60.0

    already_consumed = bool(getattr(resp, "_content_consumed", False))
    cached = getattr(resp, "_content", None)
    if already_consumed and isinstance(cached, (bytes, bytearray)):
        buf = bytes(cached)
        for off in range(0, len(buf), chunk_size):
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("已取消云端请求")
            if wall_deadline is not None and time.monotonic() >= wall_deadline:
                raise TimeoutError("读取响应体超过总时限。")
            yield buf[off : off + chunk_size]
        return

    raw = getattr(resp, "raw", None)
    use_raw_read = False
    if raw is not None and (hasattr(raw, "read1") or hasattr(raw, "read")):
        _raw_fn = getattr(raw, "read1", None) or getattr(raw, "read")
        try:
            probe_timeout = eff_idle
            if wall_deadline is not None:
                rem = wall_deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("读取响应体超过总时限。")
                probe_timeout = min(probe_timeout, rem)
            _set_raw_socket_timeout(resp, probe_timeout)
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("已取消云端请求")
            try:
                first = _raw_fn(chunk_size, decode_content=False)
            except TypeError:
                first = _raw_fn(chunk_size)
            if isinstance(first, (bytes, bytearray)):
                use_raw_read = True
                if not first:
                    return
                last_t = time.monotonic()
                if wall_deadline is not None and last_t >= wall_deadline:
                    raise TimeoutError("读取响应体超过总时限。")
                yield bytes(first)
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError("已取消云端请求")
                    now = time.monotonic()
                    if wall_deadline is not None and now >= wall_deadline:
                        raise TimeoutError("读取响应体超过总时限。")
                    if now - last_t > eff_idle:
                        raise TimeoutError("读取响应体空闲超时。")
                    next_to = eff_idle - (now - last_t)
                    if wall_deadline is not None:
                        next_to = min(next_to, wall_deadline - now)
                    _set_raw_socket_timeout(resp, next_to)
                    try:
                        chunk = _raw_fn(chunk_size, decode_content=False)
                    except TypeError:
                        chunk = _raw_fn(chunk_size)
                    if not chunk:
                        break
                    last_t = time.monotonic()
                    if wall_deadline is not None and last_t >= wall_deadline:
                        raise TimeoutError("读取响应体超过总时限。")
                    yield bytes(chunk)
                return
        except (InterruptedError, TimeoutError):
            CancellableRequestScope._force_close(resp)
            raise
        except (
            requests.exceptions.Timeout,
            _urllib3_exc.TimeoutError,
            socket.timeout,
            TimeoutError,
        ) as exc:
            CancellableRequestScope._force_close(resp)
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("已取消云端请求") from exc
            raise TimeoutError("读取响应体超时。") from exc
        except (
            requests.exceptions.ChunkedEncodingError,
            requests.exceptions.ConnectionError,
            _urllib3_exc.ProtocolError,
            OSError,
        ) as exc:
            CancellableRequestScope._force_close(resp)
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("已取消云端请求") from exc
            raise

    if not use_raw_read:
        if isinstance(cached, (bytes, bytearray)):
            buf = bytes(cached)
            for off in range(0, len(buf), chunk_size):
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("已取消云端请求")
                if wall_deadline is not None and time.monotonic() >= wall_deadline:
                    raise TimeoutError("读取响应体超过总时限。")
                yield buf[off : off + chunk_size]
            return
        # Fallback for mock objects implementing only iter_content
        if hasattr(resp, "iter_content"):
            for chunk in resp.iter_content(chunk_size=chunk_size):
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("已取消云端请求")
                now = time.monotonic()
                if wall_deadline is not None and now >= wall_deadline:
                    raise TimeoutError("读取响应体超过总时限。")
                if now - last_t > eff_idle:
                    raise TimeoutError("读取响应体空闲超时。")
                if isinstance(chunk, (bytes, bytearray)) and chunk:
                    last_t = now
                    yield bytes(chunk)


def read_response_bytes_bounded(
    resp: requests.Response,
    *,
    max_bytes: int = DEFAULT_MAX_DECOMPRESSED_BYTES,
    idle_timeout: float = 60.0,
    wall_timeout: float | None = None,
    cancel_event: threading.Event | None = None,
) -> bytes:
    """Read raw response body enforcing byte limit, idle timeout, wall timeout, and cancellation."""
    limit = max(1, int(max_bytes))
    chunks: list[bytes] = []
    total = 0
    for chunk in _iter_raw_chunks(
        resp,
        chunk_size=65536,
        idle_timeout=idle_timeout,
        wall_timeout=wall_timeout,
        cancel_event=cancel_event,
    ):
        total += len(chunk)
        if total > limit:
            CancellableRequestScope._force_close(resp)
            raise RuntimeError(f"响应体积超出安全上限（{limit // (1024 * 1024) or 1} MB）。")
        chunks.append(chunk)
    return b"".join(chunks)


def _decompress_gzip_or_deflate(raw_iter: Any, encoding: str, max_bytes: int) -> bytes:
    """Strictly bounded streaming decompression for `gzip`/`x-gzip`/`deflate`."""
    limit_mb = max(1, max_bytes // (1024 * 1024))
    is_gzip = encoding in ("gzip", "x-gzip")
    wbits = (16 + zlib.MAX_WBITS) if is_gzip else zlib.MAX_WBITS
    label = "Gzip" if is_gzip else "Deflate"

    raw_retry_cap = min(max_bytes, 2 * 1024 * 1024)
    raw_chunks: list[bytes] | None = [] if not is_gzip else None
    raw_buffered = 0
    decomp = zlib.decompressobj(wbits)
    out_chunks: list[bytes] = []
    total = 0
    saw_data = False
    saw_member_eof = False
    fed_since_reset = False
    try:
        for chunk in raw_iter:
            if not chunk:
                continue
            saw_data = True
            if raw_chunks is not None:
                if raw_buffered + len(chunk) <= raw_retry_cap:
                    raw_chunks.append(chunk)
                    raw_buffered += len(chunk)
                else:
                    # Avoid holding a full second copy of multi-MB bad deflate streams in memory
                    raw_chunks = None
            pending = chunk
            while pending:
                rem = max_bytes - total
                fed_since_reset = True
                piece = decomp.decompress(pending, rem + 1)
                total += len(piece)
                if total > max_bytes:
                    raise RuntimeError(f"响应 {label} 解压后体积超出安全上限（{limit_mb} MB）。")
                if piece:
                    out_chunks.append(piece)
                if is_gzip and decomp.eof:
                    saw_member_eof = True
                    leftover = decomp.unused_data
                    decomp = zlib.decompressobj(wbits)
                    fed_since_reset = False
                    pending = leftover
                else:
                    pending = decomp.unconsumed_tail
        if not saw_data:
            return b""
        if not is_gzip or fed_since_reset:
            rem = max_bytes - total
            tail = decomp.flush(rem + 1)
            total += len(tail)
            if total > max_bytes:
                raise RuntimeError(f"响应 {label} 解压后体积超出安全上限（{limit_mb} MB）。")
            if tail:
                out_chunks.append(tail)
            if is_gzip and decomp.eof:
                saw_member_eof = True
                leftover = decomp.unused_data
                fed_since_reset = False
                while leftover:
                    decomp = zlib.decompressobj(wbits)
                    fed_since_reset = True
                    rem = max_bytes - total
                    piece = decomp.decompress(leftover, rem + 1)
                    total += len(piece)
                    if total > max_bytes:
                        raise RuntimeError(f"响应 {label} 解压后体积超出安全上限（{limit_mb} MB）。")
                    if piece:
                        out_chunks.append(piece)
                    if not decomp.eof:
                        tail2 = decomp.flush(max_bytes - total + 1)
                        total += len(tail2)
                        if total > max_bytes:
                            raise RuntimeError(f"响应 {label} 解压后体积超出安全上限（{limit_mb} MB）。")
                        if tail2:
                            out_chunks.append(tail2)
                    if not decomp.eof:
                        raise RuntimeError(f"响应 {label} 解压数据不完整或已损坏。")
                    saw_member_eof = True
                    leftover = decomp.unused_data
                    fed_since_reset = False
        if is_gzip:
            if fed_since_reset or not saw_member_eof:
                raise RuntimeError(f"响应 {label} 解压数据不完整或已损坏。")
        elif not decomp.eof:
            raise RuntimeError(f"响应 {label} 解压数据不完整或已损坏。")
        return b"".join(out_chunks)
    except RuntimeError:
        raise
    except zlib.error as exc:
        if not is_gzip and raw_chunks is not None:
            # Retry raw deflate (-MAX_WBITS) for servers omitting the zlib header
            decomp2 = zlib.decompressobj(-zlib.MAX_WBITS)
            out2: list[bytes] = []
            tot2 = 0
            try:
                for chunk in raw_chunks:
                    pending = chunk
                    while pending:
                        rem = max_bytes - tot2
                        piece = decomp2.decompress(pending, rem + 1)
                        tot2 += len(piece)
                        if tot2 > max_bytes:
                            raise RuntimeError(f"响应 Deflate 解压后体积超出安全上限（{limit_mb} MB）。")
                        if piece:
                            out2.append(piece)
                        pending = decomp2.unconsumed_tail
                rem = max_bytes - tot2
                tail2 = decomp2.flush(rem + 1)
                tot2 += len(tail2)
                if tot2 > max_bytes:
                    raise RuntimeError(f"响应 Deflate 解压后体积超出安全上限（{limit_mb} MB）。")
                if tail2:
                    out2.append(tail2)
                if not decomp2.eof:
                    raise RuntimeError("响应 Deflate 解压数据不完整或已损坏。")
                return b"".join(out2)
            except RuntimeError:
                raise
            except zlib.error as exc2:
                raise RuntimeError(f"响应 Deflate 解压失败：{exc2}") from exc2
        raise RuntimeError(f"响应 {label} 解压失败：{exc}") from exc


def _decompress_brotli(raw_iter: Any, max_bytes: int) -> bytes:
    """Strictly bounded streaming Brotli decompression using `output_buffer_limit`."""
    try:
        import brotli  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("当前环境缺少 brotli 解压组件，无法解析 Brotli 压缩响应。") from exc
    limit_mb = max(1, max_bytes // (1024 * 1024))
    decomp = brotli.Decompressor()
    out_chunks: list[bytes] = []
    total = 0
    saw_data = False
    try:
        for chunk in raw_iter:
            if not chunk:
                continue
            saw_data = True
            rem = max_bytes - total
            step_lim = min(65536, rem + 1)
            piece = decomp.process(chunk, output_buffer_limit=step_lim)
            total += len(piece)
            if total > max_bytes:
                raise RuntimeError(f"响应解压后体积超出安全上限（{limit_mb} MB）。")
            if piece:
                out_chunks.append(piece)
            while not decomp.can_accept_more_data():
                rem = max_bytes - total
                step_lim = min(65536, rem + 1)
                piece = decomp.process(b"", output_buffer_limit=step_lim)
                total += len(piece)
                if total > max_bytes:
                    raise RuntimeError(f"响应解压后体积超出安全上限（{limit_mb} MB）。")
                if piece:
                    out_chunks.append(piece)
                elif not decomp.can_accept_more_data():
                    break
        if not saw_data:
            return b""
        while not decomp.is_finished():
            rem = max_bytes - total
            step_lim = min(65536, rem + 1)
            piece = decomp.process(b"", output_buffer_limit=step_lim)
            if not piece:
                break
            total += len(piece)
            if total > max_bytes:
                raise RuntimeError(f"响应解压后体积超出安全上限（{limit_mb} MB）。")
            out_chunks.append(piece)
        if not decomp.is_finished():
            raise RuntimeError("响应 Brotli 解压数据不完整或已损坏。")
        return b"".join(out_chunks)
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"响应 Brotli 解压失败：{exc}") from exc


class _ZstdFrameTracker:
    """O(1)-memory RFC 8878 Zstd frame boundary validator for streaming decompression."""

    _STATE_MAGIC = 0
    _STATE_SKIP_LEN = 1
    _STATE_SKIP_BODY = 2
    _STATE_FHD = 3
    _STATE_HDR_REST = 4
    _STATE_BLOCK_HDR = 5
    _STATE_BLOCK_BODY = 6
    _STATE_CHECKSUM = 7

    def __init__(self) -> None:
        self._state = self._STATE_MAGIC
        self._buf = bytearray()
        self._need = 4
        self._skip_rem = 0
        self._has_checksum = False
        self._last_block = False
        self.frames_completed = 0
        self.invalid = False

    def feed(self, data: bytes | bytearray | memoryview) -> None:
        if self.invalid or not data:
            return
        mv = memoryview(data)
        pos = 0
        n = len(mv)
        while pos < n and not self.invalid:
            if self._state in (self._STATE_SKIP_BODY, self._STATE_BLOCK_BODY):
                take = min(self._skip_rem, n - pos)
                self._skip_rem -= take
                pos += take
                if self._skip_rem == 0:
                    if self._state == self._STATE_SKIP_BODY:
                        self.frames_completed += 1
                        self._state = self._STATE_MAGIC
                        self._need = 4
                    elif self._last_block:
                        if self._has_checksum:
                            self._state = self._STATE_CHECKSUM
                            self._need = 4
                        else:
                            self.frames_completed += 1
                            self._state = self._STATE_MAGIC
                            self._need = 4
                    else:
                        self._state = self._STATE_BLOCK_HDR
                        self._need = 3
                continue

            take = min(self._need - len(self._buf), n - pos)
            self._buf.extend(mv[pos : pos + take])
            pos += take
            if len(self._buf) < self._need:
                return

            raw = bytes(self._buf)
            self._buf.clear()
            if self._state == self._STATE_MAGIC:
                magic = int.from_bytes(raw, "little")
                if magic == 0xFD2FB528:
                    self._state = self._STATE_FHD
                    self._need = 1
                elif 0x184D2A50 <= magic <= 0x184D2A5F:
                    self._state = self._STATE_SKIP_LEN
                    self._need = 4
                else:
                    self.invalid = True
            elif self._state == self._STATE_SKIP_LEN:
                skip_len = int.from_bytes(raw, "little")
                if skip_len == 0:
                    self.frames_completed += 1
                    self._state = self._STATE_MAGIC
                    self._need = 4
                else:
                    self._skip_rem = skip_len
                    self._state = self._STATE_SKIP_BODY
            elif self._state == self._STATE_FHD:
                fhd = raw[0]
                if (fhd >> 3) & 0x01:
                    self.invalid = True
                    continue
                fcs_flag = (fhd >> 6) & 0x03
                single_seg = (fhd >> 5) & 0x01
                self._has_checksum = bool((fhd >> 2) & 0x01)
                dict_id_flag = fhd & 0x03
                win_len = 0 if single_seg else 1
                dict_len = (0, 1, 2, 4)[dict_id_flag]
                fcs_len = (1 if single_seg else 0, 2, 4, 8)[fcs_flag]
                hdr_rest = win_len + dict_len + fcs_len
                if hdr_rest == 0:
                    self._state = self._STATE_BLOCK_HDR
                    self._need = 3
                else:
                    self._state = self._STATE_HDR_REST
                    self._need = hdr_rest
            elif self._state == self._STATE_HDR_REST:
                self._state = self._STATE_BLOCK_HDR
                self._need = 3
            elif self._state == self._STATE_BLOCK_HDR:
                bh = raw[0] | (raw[1] << 8) | (raw[2] << 16)
                self._last_block = bool(bh & 0x01)
                block_type = (bh >> 1) & 0x03
                block_size = bh >> 3
                if block_type == 3:
                    self.invalid = True
                    continue
                payload_len = 1 if block_type == 1 else block_size
                if payload_len == 0:
                    if self._last_block:
                        if self._has_checksum:
                            self._state = self._STATE_CHECKSUM
                            self._need = 4
                        else:
                            self.frames_completed += 1
                            self._state = self._STATE_MAGIC
                            self._need = 4
                    else:
                        self._state = self._STATE_BLOCK_HDR
                        self._need = 3
                else:
                    self._skip_rem = payload_len
                    self._state = self._STATE_BLOCK_BODY
            elif self._state == self._STATE_CHECKSUM:
                self.frames_completed += 1
                self._state = self._STATE_MAGIC
                self._need = 4

    def is_clean_eof(self) -> bool:
        return (not self.invalid) and self.frames_completed > 0 and self._state == self._STATE_MAGIC and not self._buf


class _ChunkIterReader(io.RawIOBase):
    """Adapts a chunk iterator into a readable stream with O(1)-memory Zstd frame validation."""

    def __init__(self, chunk_iter: Any) -> None:
        self._iter = iter(chunk_iter)
        self._buf = b""
        self.saw_data = False
        self.tracker = _ZstdFrameTracker()

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        if not self._buf:
            try:
                nxt = next(self._iter)
            except StopIteration:
                return 0
            while not nxt:
                try:
                    nxt = next(self._iter)
                except StopIteration:
                    return 0
            self.saw_data = True
            self._buf = nxt
        n = min(len(b), len(self._buf))
        chunk = self._buf[:n]
        b[:n] = chunk
        self._buf = self._buf[n:]
        self.tracker.feed(chunk)
        return n

    def has_unread_data(self) -> bool:
        if self._buf:
            return True
        for nxt in self._iter:
            if nxt:
                self.saw_data = True
                return True
        return False


def _decompress_zstd(raw_iter: Any, max_bytes: int) -> bytes:
    """Strictly bounded streaming Zstd decompression rejecting bombs, corrupt headers & truncated frames of any size."""
    try:
        import zstandard  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("当前环境缺少 zstandard 解压组件，无法解析 Zstd 压缩响应。") from exc
    limit_mb = max(1, max_bytes // (1024 * 1024))
    dctx = zstandard.ZstdDecompressor()
    src = _ChunkIterReader(raw_iter)
    out_chunks: list[bytes] = []
    total = 0
    try:
        with dctx.stream_reader(src, read_size=16384, read_across_frames=True, closefd=False) as reader:
            while True:
                rem = max_bytes - total
                piece = reader.read(min(65536, rem + 1))
                if not piece:
                    break
                total += len(piece)
                if total > max_bytes:
                    raise RuntimeError(f"响应 Zstd 解压后体积超出安全上限（{limit_mb} MB）。")
                out_chunks.append(piece)
        if not src.saw_data:
            return b""
        # Streaming RFC 8878 frame verification detects truncated/corrupt frames even above 8 MB with O(1) memory
        if src.has_unread_data() or not src.tracker.is_clean_eof():
            raise RuntimeError("响应 Zstd 解压数据不完整或已损坏。")
        return b"".join(out_chunks)
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"响应 Zstd 解压失败：{exc}") from exc


def _decompress_bytes_single(data: bytes, encoding: str, max_bytes: int) -> bytes:
    chunk_iter = (data[off : off + 16384] for off in range(0, len(data), 16384))
    if encoding in ("gzip", "x-gzip", "deflate"):
        return _decompress_gzip_or_deflate(chunk_iter, encoding, max_bytes)
    if encoding == "br":
        return _decompress_brotli(chunk_iter, max_bytes)
    if encoding == "zstd":
        return _decompress_zstd(chunk_iter, max_bytes)
    raise RuntimeError(f"不支持的响应压缩格式：{encoding}")


def decode_response_content(
    resp: requests.Response,
    *,
    max_decompressed_bytes: int = DEFAULT_MAX_DECOMPRESSED_BYTES,
    idle_timeout: float = 60.0,
    wall_timeout: float | None = None,
    cancel_event: threading.Event | None = None,
) -> bytes:
    """Read & decompress `resp` strictly from raw wire bytes (`decode_content=False`) with bomb/corruption checks."""
    limit = max(1, int(max_decompressed_bytes))
    if getattr(resp, "_naiwa_decoded", False) and isinstance(getattr(resp, "_content", None), (bytes, bytearray)):
        buf = bytes(resp._content)
        if len(buf) > limit:
            raise RuntimeError(f"响应体积超出安全上限（{max(1, limit // (1024 * 1024))} MB）。")
        return buf

    hdrs = getattr(resp, "headers", None) or {}
    enc_raw = str(hdrs.get("Content-Encoding") or hdrs.get("content-encoding") or "").strip().lower()
    encodings = [e.strip() for e in enc_raw.split(",") if e.strip() and e.strip() != "identity"]

    if not encodings:
        return read_response_bytes_bounded(
            resp,
            max_bytes=limit,
            idle_timeout=idle_timeout,
            wall_timeout=wall_timeout,
            cancel_event=cancel_event,
        )

    # Reject unknown encodings loudly before allocating buffers
    for enc in encodings:
        if enc not in ("gzip", "x-gzip", "deflate", "br", "zstd"):
            CancellableRequestScope._force_close(resp)
            raise RuntimeError(f"不支持的响应压缩格式：{enc}")

    raw_iter = _iter_raw_chunks(
        resp,
        chunk_size=65536,
        idle_timeout=idle_timeout,
        wall_timeout=wall_timeout,
        cancel_event=cancel_event,
    )
    try:
        if len(encodings) == 1:
            enc = encodings[0]
            if enc in ("gzip", "x-gzip", "deflate"):
                return _decompress_gzip_or_deflate(raw_iter, enc, limit)
            if enc == "br":
                return _decompress_brotli(raw_iter, limit)
            return _decompress_zstd(raw_iter, limit)
        # Multiple stacked Content-Encodings: bound wire read, then decode in reverse order
        cur = read_response_bytes_bounded(
            resp,
            max_bytes=limit,
            idle_timeout=idle_timeout,
            wall_timeout=wall_timeout,
            cancel_event=cancel_event,
        )
        for enc in reversed(encodings):
            cur = _decompress_bytes_single(cur, enc, limit)
        return cur
    except (RuntimeError, TimeoutError, InterruptedError):
        CancellableRequestScope._force_close(resp)
        raise


def parse_retry_after(value: str | None) -> float | None:
    """Parse HTTP `Retry-After` header (finite seconds or HTTP-Date) into wait seconds."""
    if not value:
        return None
    clean = str(value).strip()
    if not clean:
        return None
    try:
        secs = float(clean)
        if not math.isfinite(secs):
            return None
        return max(0.0, min(60.0, secs))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(clean)
        secs = dt.timestamp() - time.time()
        if not math.isfinite(secs):
            return None
        return max(0.0, min(60.0, secs))
    except (TypeError, ValueError, OverflowError):
        return None


def extract_trace_ids(headers: Any = None, body: Any = None) -> dict[str, str]:
    """Collect request/task tracing IDs so users can submit refund tickets to relays."""
    out: dict[str, str] = {}
    if headers:
        for k, v in dict(headers).items():
            low = str(k).lower()
            if low in _TRACE_HEADER_KEYS and v:
                out[low] = str(v).strip()
    if isinstance(body, dict):
        for key in ("request_id", "task_id", "id", "generation_id", "trace_id"):
            val = body.get(key)
            if isinstance(val, (str, int)) and str(val).strip():
                out[f"body_{key}"] = str(val).strip()
        if isinstance(body.get("output"), dict):
            tid = body["output"].get("task_id")
            if tid:
                out["body_task_id"] = str(tid).strip()
        if isinstance(body.get("data"), dict):
            for key in ("task_id", "id", "request_id"):
                val = body["data"].get(key)
                if val:
                    out.setdefault(f"body_{key}", str(val).strip())
    return out


def _extract_nested_error_msg(payload: Any, *, _depth: int = 0) -> str:
    """Recursively extract concise error message from nested API envelopes (`depth <= 4`)."""
    if _depth > 4:
        return ""
    if isinstance(payload, str):
        s = payload.strip()
        if s.startswith("{") or s.startswith("["):
            try:
                parsed = json.loads(s)
                inner = _extract_nested_error_msg(parsed, _depth=_depth + 1)
                if inner:
                    return inner
            except (ValueError, RecursionError):
                pass
        return s
    if isinstance(payload, list):
        parts: list[str] = []
        for item in payload[:3]:
            if isinstance(item, dict):
                loc = item.get("loc")
                msg_v = item.get("msg") or item.get("message")
                if msg_v:
                    if isinstance(loc, list) and loc:
                        loc_txt = ".".join(str(x) for x in loc[-2:])
                        parts.append(f"{loc_txt}: {msg_v}")
                    else:
                        parts.append(str(msg_v).strip())
            elif isinstance(item, str) and item.strip():
                parts.append(item.strip())
        return "; ".join(parts)
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            # Prefer OpenRouter upstream `error.metadata.raw` if it yields a more specific message
            meta = err.get("metadata")
            if isinstance(meta, dict) and meta.get("raw"):
                raw_msg = _extract_nested_error_msg(meta["raw"], _depth=_depth + 1)
                if raw_msg:
                    return raw_msg
            for k in ("message", "msg", "detail", "code", "type"):
                v = err.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
        elif isinstance(err, str) and err.strip():
            return err.strip()
        errs = payload.get("errors")
        if isinstance(errs, list) and errs:
            extracted = _extract_nested_error_msg(errs, _depth=_depth + 1)
            if extracted:
                return extracted
        detail = payload.get("detail")
        if isinstance(detail, (dict, list)):
            extracted = _extract_nested_error_msg(detail, _depth=_depth + 1)
            if extracted:
                return extracted
        for k in ("message", "msg", "err_msg", "status_msg", "detail", "error_message"):
            v = payload.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        for nested_k in ("base_resp", "data", "output", "Resp"):
            nested = payload.get(nested_k)
            if isinstance(nested, dict):
                for k in ("status_msg", "message", "msg", "err_msg", "ErrMsg"):
                    v = nested.get(k)
                    if isinstance(v, str) and v.strip():
                        return v.strip()
                nested_msg = _extract_nested_error_msg(nested.get("error"), _depth=_depth + 1) if nested.get("error") else ""
                if nested_msg:
                    return nested_msg
    return ""


def _extract_error_code_str(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    err = payload.get("error")
    if isinstance(err, dict):
        for k in ("code", "type"):
            v = err.get(k)
            if v is not None and not isinstance(v, bool) and str(v).strip():
                return str(v).strip()
    code_v = payload.get("code")
    if code_v is not None and not isinstance(code_v, bool) and str(code_v).strip():
        return str(code_v).strip()
    return ""


def _mask_quoted_echo(message: str) -> str:
    """Mask quoted user/parameter echo values (e.g. `'余额不足'`) so they don't poison error classification."""
    if not message:
        return ""
    masked = re.sub(r"'[^']*'", "''", message)
    masked = re.sub(r'"[^"]*"', '""', masked)
    masked = re.sub(r"`[^`]*`", "``", masked)
    return masked


def _classify_error_category(
    status_code: int,
    message: str,
    *,
    html_waf: bool = False,
    raw_code: str = "",
) -> tuple[str, bool]:
    """Classify errors with strict priority: deprecated -> network/WAF -> safety -> region -> permission -> billing -> auth -> rate_limit -> payload -> timeout -> relay."""
    raw_msg = str(message or "")
    masked_msg = _mask_quoted_echo(raw_msg)
    low = masked_msg.lower()
    code_low = str(raw_code or "").lower()
    combined = f"{low} {code_low}"

    if status_code == 410 or "deprecated_model_key" in combined:
        return "deprecated", False
    if html_waf or "cloudflare" in low or "err_ngrok_6024" in low or "just a moment" in low:
        return "network", False
    # Safety MUST run before 400/422 payload checks
    if any(
        k in combined
        for k in (
            "content_filtered",
            "image_safety",
            "moderated",
            "risk_control",
            "web_risk_control_message_reject_generation",
            "safety policy",
        )
    ):
        return "safety", False
    # Region blocks MUST run before generic 403 auth
    if any(
        k in combined
        for k in (
            "country, region, or territory not supported",
            "region not supported",
            "unsupported_country",
            "not available in your country",
            "not available in your region",
            "area not supported",
        )
    ):
        return "region", False
    # Client restriction before generic 401/403 auth
    if any(k in combined for k in ("unauthorized client", "client not allowed", "forbidden client")):
        return "permission", False
    # Quota/billing MUST run before generic 429 rate_limit so 429 insufficient_quota is never retried blindly
    if status_code == 402 or any(
        k in combined
        for k in (
            "insufficient_quota",
            "billing_hard_limit_reached",
            "arrearage",
            "insufficient_balance",
            "credit balance",
            "requires more credits",
            "exceeded your current quota",
            "current quota",
            "quota exceeded",
            "out of quota",
            "account overdue",
            "余额不足",
            "额度已用尽",
            "预扣费失败",
            "欠费",
        )
    ):
        return "billing", False
    if status_code in (401, 403) or any(
        k in combined for k in ("invalid_api_key", "unauthorized", "无权使用模型", "invalid token")
    ):
        return "auth", False
    if status_code == 429 or any(
        k in combined for k in ("rate limit", "rate_limit", "too many requests", "上游负载已饱和")
    ):
        return "rate_limit", True
    if status_code in (400, 413, 422) or any(
        k in combined for k in ("payload too large", "unknown parameter", "invalid parameter")
    ):
        return "payload", False
    if status_code in (408, 504, 524) or any(k in combined for k in ("timed out", "timeout")):
        return "timeout", False
    if status_code >= 500 or "无可用渠道" in masked_msg or "no available channel" in combined:
        return "relay", False
    return "relay", False


def detect_embedded_error(
    status_code: int,
    headers: Any,
    text: str,
    payload: Any,
    *,
    dialect: str = "",
) -> dict[str, Any] | None:
    """Detect HTTP 200 HTML/WAF/XML traps, Turnstile challenges, and embedded JSON error envelopes."""
    hdrs_low = {str(k).lower(): str(v) for k, v in (dict(headers).items() if headers else ())}
    ctype = hdrs_low.get("content-type", "").split(";", 1)[0].strip().lower()
    head_text = (text or "")[:1024]
    low_head = head_text.lower().lstrip()
    dialect_low = (dialect or "").lower()

    # 1. Stability / header-level content filtering
    finish_hdr = hdrs_low.get("finish-reason", "").strip().upper()
    if finish_hdr in ("CONTENT_FILTERED", "SAFETY", "BLOCKED"):
        return {
            "category": "safety",
            "message": f"生成结果触发平台内容审核（{finish_hdr}）。",
            "retryable": False,
            "raw_code": finish_hdr,
        }

    # 2. Cloudflare WAF / Turnstile / Ngrok interstitial / HTML masquerading as 200 OK
    cf_mitigated = hdrs_low.get("cf-mitigated", "").lower()
    is_parsed_json = isinstance(payload, (dict, list)) and ("json" in ctype or not ctype)
    if cf_mitigated == "challenge":
        return {
            "category": "network",
            "message": f"请求被 Cloudflare 防护页面拦截（HTTP {status_code}），请更换代理节点或检查中转站接入域名。",
            "retryable": False,
            "raw_code": status_code,
        }
    is_html = False
    if not (is_parsed_json and "json" in ctype):
        is_html = (
            "text/html" in ctype
            or low_head.startswith("<!doctype")
            or low_head.startswith("<html")
            or (
                not is_parsed_json
                and (
                    "err_ngrok_6024" in low_head
                    or "attention required" in low_head
                    or "just a moment..." in low_head
                )
            )
        )
    if is_html:
        if "err_ngrok_6024" in low_head:
            msg = "检测到 Ngrok 免费版拦截页（ERR_NGROK_6024），请使用原生客户端并附带 ngrok-skip-browser-warning 请求头。"
        elif "just a moment" in low_head or "attention required" in low_head:
            msg = f"请求被 Cloudflare 防护页面拦截（HTTP {status_code}），请更换代理节点或检查中转站接入域名。"
        elif status_code == 524:
            msg = "网关等待上游响应超时（Cloudflare 524，超过约 100 秒），请核对中转站后台是否已扣费出图。"
        else:
            msg = f"接口返回了网页（HTML，HTTP {status_code}）而非模型数据，请检查 Base URL 是否漏写 /v1 或地址填错。"
        return {"category": "network", "message": msg, "retryable": False, "raw_code": status_code}

    # 2b. HTTP 200 XML error documents (e.g. OSS/S3 AccessDenied)
    if ("xml" in ctype or low_head.startswith("<?xml")) and ("<error" in low_head or "<code" in low_head):
        m_code = re.search(r"<Code>([^<]+)</Code>", head_text, flags=re.IGNORECASE)
        m_msg = re.search(r"<Message>([^<]+)</Message>", head_text, flags=re.IGNORECASE)
        raw_c = m_code.group(1).strip() if m_code else status_code
        msg = m_msg.group(1).strip() if m_msg else f"接口返回了 XML 错误页（{raw_c}）。"
        cat, ret = _classify_error_category(status_code, msg, raw_code=str(raw_c))
        return {"category": cat, "message": msg, "retryable": ret, "raw_code": raw_c}

    # 3. Embedded JSON errors (HTTP 200 error syndrome)
    if isinstance(payload, dict):
        err_code_str = _extract_error_code_str(payload)
        if payload.get("error"):
            msg = _extract_nested_error_msg(payload) or "云端接口返回错误"
            cat, ret = _classify_error_category(status_code, msg, raw_code=err_code_str)
            return {"category": cat, "message": msg, "retryable": ret, "raw_code": status_code}
        if isinstance(payload.get("errors"), list) and payload["errors"]:
            msg = _extract_nested_error_msg(payload) or "云端接口返回错误列表"
            cat, ret = _classify_error_category(status_code, msg, raw_code=err_code_str)
            return {"category": cat, "message": msg, "retryable": ret, "raw_code": status_code}
        if payload.get("success") is False:
            msg = _extract_nested_error_msg(payload) or "接口返回 success=false"
            cat, ret = _classify_error_category(status_code, msg, raw_code=err_code_str)
            return {"category": cat, "message": msg, "retryable": ret, "raw_code": payload.get("code", status_code)}
        if str(payload.get("status") or "").strip().lower() == "error":
            msg = _extract_nested_error_msg(payload) or "接口返回 status=error"
            cat, ret = _classify_error_category(status_code, msg, raw_code=err_code_str)
            return {"category": cat, "message": msg, "retryable": ret, "raw_code": "error"}
        if payload.get("is_image_safe") is False:
            return {"category": "safety", "message": "生成图片未通过安全审查（is_image_safe=false）。", "retryable": False, "raw_code": "SAFETY"}

        base_resp = payload.get("base_resp")
        if isinstance(base_resp, dict) and base_resp.get("status_code") is not None:
            raw_bcode = base_resp["status_code"]
            if str(raw_bcode).strip() != "":
                try:
                    bcode = int(raw_bcode)
                except (TypeError, ValueError):
                    bcode = -1
                if bcode != 0:
                    msg = str(base_resp.get("status_msg") or f"MiniMax 错误码 {bcode}")
                    cat, ret = _classify_error_category(status_code if status_code >= 400 else 400, msg, raw_code=str(bcode))
                    if bcode in (1004, 2049):
                        cat = "auth"
                    elif bcode == 1008:
                        cat = "billing"
                    return {"category": cat, "message": msg, "retryable": ret, "raw_code": bcode}

        err_code_pix = payload.get("ErrCode")
        if err_code_pix is not None and str(err_code_pix) not in ("0", ""):
            msg = str(payload.get("ErrMsg") or f"PixVerse 错误码 {err_code_pix}")
            return {"category": "relay", "message": msg, "retryable": False, "raw_code": err_code_pix}

        code_val = payload.get("code")
        if code_val is not None and not isinstance(code_val, bool):
            code_str = str(code_val).strip().lower()
            has_valid_result = bool(
                payload.get("data")
                or payload.get("task_id")
                or payload.get("id")
                or payload.get("output")
            )
            is_neg_num = False
            try:
                num_code = int(code_val)
                is_neg_num = num_code < 0
            except (TypeError, ValueError):
                num_code = None

            semantic_err_code = any(
                tok in code_str
                for tok in (
                    "error",
                    "fail",
                    "limit",
                    "quota",
                    "invalid",
                    "unauth",
                    "forbid",
                    "denied",
                    "reject",
                    "arrearage",
                    "balance",
                    "exceeded",
                    "safety",
                    "timeout",
                )
            )
            if dialect_low in ("volc_cv", "jimeng_cv"):
                if num_code != 10000:
                    msg = _extract_nested_error_msg(payload) or f"火山视觉错误码 {code_val}"
                    return {"category": "relay", "message": msg, "retryable": False, "raw_code": code_val}
            elif is_neg_num:
                msg = _extract_nested_error_msg(payload) or f"中转站返回负错误码 {code_val}"
                cat, ret = _classify_error_category(status_code, msg, raw_code=code_str)
                return {"category": cat, "message": msg, "retryable": ret, "raw_code": code_val}
            elif code_str not in ("0", "1", "200", "10000", "ok", "success", "succeeded", ""):
                if dialect_low == "midjourney" and code_str == "22":
                    return None
                is_high_num_err = (num_code is not None) and (num_code >= 4000)
                if (
                    not has_valid_result
                    or is_high_num_err
                    or semantic_err_code
                    or code_str in ("400", "401", "402", "403", "404", "410", "429", "500", "502", "503", "504", "21", "23", "24")
                ):
                    msg = _extract_nested_error_msg(payload) or f"业务错误码 {code_val}"
                    cat, ret = _classify_error_category(num_code or status_code, msg, raw_code=code_str)
                    return {"category": cat, "message": msg, "retryable": ret, "raw_code": code_val}

        msg_hint = _extract_nested_error_msg(payload)
        if msg_hint and not payload.get("data") and not payload.get("output") and not payload.get("task_id"):
            hint_low = msg_hint.lower()
            for marker in _CN_ERROR_MARKERS:
                if marker.lower() in hint_low:
                    cat, ret = _classify_error_category(status_code, msg_hint, raw_code=err_code_str)
                    return {"category": cat, "message": msg_hint, "retryable": ret, "raw_code": status_code}

    # 4. Non-2xx status fallback
    if status_code >= 400:
        msg = _extract_nested_error_msg(payload) or head_text.strip()[:240] or f"HTTP {status_code}"
        raw_c = _extract_error_code_str(payload)
        cat, ret = _classify_error_category(status_code, msg, raw_code=raw_c)
        return {"category": cat, "message": msg, "retryable": ret, "raw_code": raw_c or status_code}

    return None


@dataclass
class HttpAttemptResult:
    response: requests.Response
    trace_ids: dict[str, str] = field(default_factory=dict)
    attempts: int = 1
    used_proxy: bool = False
    pinned_ip: str = ""
    warnings: list[str] = field(default_factory=list)


def _strip_url_query(url: str) -> str:
    try:
        p = urllib.parse.urlsplit(str(url or ""))
        if p.scheme and p.netloc:
            return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, "", ""))
    except ValueError:
        pass
    return redact_text(str(url or ""))


def _translate_request_exception(exc: Exception, url: str) -> str:
    msg = str(exc)
    low = msg.lower()
    safe_url = redact_text(_strip_url_query(url))
    safe_msg = redact_text(msg)
    if isinstance(exc, UnicodeEncodeError) or "latin-1" in low and "can't encode" in low:
        return "请求头或 API Key 包含不支持的中文或非英文字符，请核对后重试。"
    if isinstance(exc, requests.exceptions.InvalidSchema) and "socks" in low:
        return "当前环境缺少 SOCKS 代理支持组件（PySocks），请安装 PySocks 或将代理改为 HTTP 端口（如 http://127.0.0.1:7890）。"
    if "certificate_verify_failed" in low or isinstance(exc, requests.exceptions.SSLError):
        return f"安全证书校验失败（SSL/TLS），若位于企业网络或代理下，请确认已信任系统根证书：{safe_msg[:180]}"
    if isinstance(exc, requests.exceptions.ProxyError):
        return f"无法连接本机或系统代理服务器，请检查代理软件是否已启动：{safe_msg[:180]}"
    if isinstance(exc, (requests.exceptions.Timeout, TimeoutError)):
        return f"请求超时（{safe_url}），请检查网络或中转站负载。"
    return f"网络连接失败：{safe_msg[:220]}"


@contextlib.contextmanager
def safe_http_stream(
    method: str,
    url: str,
    *,
    pinned_ip: str = "",
    headers: dict[str, str] | None = None,
    allow_loopback: bool = False,
    allow_private_lan: bool = False,
    cancel_event: threading.Event | None = None,
    allow_cf_access_env: bool = False,
    cf_access_origins: set[str] | set[tuple[str, str, int]] | list[str] | tuple[str, ...] | None = None,
    idle_timeout: float | None = None,
    wall_timeout: float | None = None,
    **kwargs: Any,
):
    """Send a single-hop streaming request, honoring proxy-first order, cookie isolation & origin-scoped tunnel headers."""
    inject_system_truststore()
    kwargs["allow_redirects"] = False
    merged_hdrs = dict(headers) if headers else {}
    merged_hdrs.setdefault("User-Agent", DEFAULT_USER_AGENT)
    merged_hdrs = apply_tunnel_headers(
        url,
        merged_hdrs,
        allowed_origins=cf_access_origins,
        allow_cf_access_env=allow_cf_access_env,
    )

    if idle_timeout is not None and "timeout" not in kwargs:
        read_to = max(0.05, float(idle_timeout))
        if wall_timeout is not None:
            read_to = min(read_to, max(0.05, float(wall_timeout)))
        kwargs["timeout"] = (min(12.0, read_to), read_to)

    use_proxy, safe_cands, block_reason = resolve_request_targets(
        url,
        allow_loopback=allow_loopback,
        allow_private_lan=allow_private_lan,
    )
    if not safe_cands:
        raise RuntimeError(block_reason or "接口地址未通过安全校验（已拦截非法或内网地址）。")

    if use_proxy:
        proxies = resolve_proxy_config(url)
        px_fp = _proxy_fingerprint(proxies)
        sess = _get_thread_session(key="proxy", trust_env=False, proxy_fingerprint=px_fp)
        with CancellableRequestScope(cancel_event) as scope:
            try:
                with sess.request(
                    method, url, headers=merged_hdrs, proxies=proxies, stream=True, **kwargs
                ) as resp:
                    scope.attach_response(resp)
                    yield resp
            except _RETRYABLE_NET_ERRORS:
                reset_thread_session("proxy")
                raise
        return

    ip_to_use = pinned_ip
    if not ip_to_use:
        ip_to_use = safe_cands[0]
    else:
        lit = _parse_literal_ip_strict(ip_to_use)
        if lit is None or not _is_ip_allowed(lit, allow_loopback=allow_loopback, allow_private_lan=allow_private_lan):
            raise RuntimeError("接口地址未通过安全校验（已拦截非法或内网地址）。")

    pinned_url, orig_host, is_https, pinned_hdrs = prepare_pinned_url_and_headers(url, ip_to_use, merged_hdrs)
    sess_key = f"direct:{'https' if is_https else 'http'}:{orig_host}:{ip_to_use}"
    sess = _get_thread_session(key=sess_key, orig_host=orig_host, is_https=is_https, trust_env=False)
    with CancellableRequestScope(cancel_event) as scope:
        try:
            with sess.request(method, pinned_url, headers=pinned_hdrs, stream=True, **kwargs) as resp:
                scope.attach_response(resp)
                yield resp
        except _RETRYABLE_NET_ERRORS:
            reset_thread_session(sess_key)
            raise


def request_with_policy(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    timeout: tuple[float, float] | float = (10.0, 60.0),
    allow_loopback: bool = False,
    allow_private_lan: bool = False,
    max_retries: int | None = None,
    allow_404_grace_sec: float = 0.0,
    started_at: float | None = None,
    cancel_event: threading.Event | None = None,
    deadline: float | None = None,
    allow_cf_access_env: bool = False,
    cf_access_origins: set[str] | set[tuple[str, str, int]] | list[str] | tuple[str, ...] | None = None,
    max_decompressed_bytes: int = DEFAULT_MAX_DECOMPRESSED_BYTES,
    idle_timeout: float | None = None,
    **kwargs: Any,
) -> HttpAttemptResult:
    """Execute an HTTP request enforcing anti-double-charge policy, bounded streaming decode, deadlines & cancellation.

    - Write/billing POST requests default to `max_retries=0` (never retried on ReadTimeout/5xx).
      Only pre-connect IP failover (ConnectTimeout / TCP refusal) runs automatically; HTTP 429 on POST
      retries only when caller explicitly passes `max_retries >= 1`, capped at `min(2, max_retries)`.
    - Non-streaming responses are ALWAYS fetched with `stream=True` and decoded strictly from raw wire
      bytes (`decode_content=False`) to defeat urllib3 automatic compression-bomb allocation.
    - 3xx redirects are never auto-followed.
    """
    inject_system_truststore()
    method_up = method.upper()
    is_get_like = method_up in ("GET", "HEAD")
    eff_retries = (4 if is_get_like else 0) if max_retries is None else max(0, int(max_retries))
    caller_stream = bool(kwargs.pop("stream", False))

    merged_hdrs = dict(headers) if headers else {}
    merged_hdrs.setdefault("User-Agent", DEFAULT_USER_AGENT)
    merged_hdrs = apply_tunnel_headers(
        url,
        merged_hdrs,
        allowed_origins=cf_access_origins,
        allow_cf_access_env=allow_cf_access_env,
    )
    use_proxy, candidates, block_reason = resolve_request_targets(
        url,
        allow_loopback=allow_loopback,
        allow_private_lan=allow_private_lan,
    )
    proxies = resolve_proxy_config(url) if use_proxy else {}
    px_fp = _proxy_fingerprint(proxies) if use_proxy else ""
    if not candidates:
        raise RuntimeError(block_reason or "云端接口地址未通过安全校验（已拦截非法或内网地址）。")

    if isinstance(timeout, (int, float)):
        base_timeout: tuple[float, float] = (min(12.0, float(timeout)), float(timeout))
    else:
        base_timeout = (float(timeout[0]), float(timeout[1]))
    eff_idle = float(idle_timeout) if idle_timeout is not None else float(base_timeout[1])

    files_arg = kwargs.get("files")

    def _rewind_files() -> None:
        if not files_arg:
            return
        items = files_arg.items() if isinstance(files_arg, dict) else files_arg
        for item in items:
            val = item[1]
            if isinstance(val, tuple) and len(val) >= 2 and hasattr(val[1], "seek"):
                try:
                    val[1].seek(0)
                except Exception:
                    pass
            elif hasattr(val, "seek"):
                try:
                    val.seek(0)
                except Exception:
                    pass

    def _sleep_cancel(secs: float) -> None:
        if cancel_event is None:
            time.sleep(max(0.0, secs))
        elif cancel_event.wait(timeout=max(0.0, secs)):
            raise InterruptedError("已取消云端请求")

    def _clamped_timeout() -> tuple[float, float]:
        if deadline is None:
            return base_timeout
        rem = deadline - time.time()
        if rem <= 0:
            raise RuntimeError(_translate_request_exception(TimeoutError("deadline exceeded"), url))
        return (max(0.05, min(base_timeout[0], rem)), max(0.05, min(base_timeout[1], rem)))

    attempts = 0
    ip_idx = 0
    grace_404_count = 0
    t_origin = started_at if started_at is not None else time.time()
    max_429_for_post = min(2, eff_retries)
    post_429_used = 0

    while True:
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("已取消云端请求")
        attempt_timeout = _clamped_timeout()
        attempts += 1
        pinned_ip = candidates[min(ip_idx, len(candidates) - 1)]
        try:
            with CancellableRequestScope(cancel_event) as scope:
                if use_proxy:
                    req_url = url
                    req_hdrs = merged_hdrs
                    req_proxies: dict[str, str] | None = proxies
                    orig_host = ""
                    is_https = False
                    sess_key = "proxy"
                else:
                    req_url, orig_host, is_https, req_hdrs = prepare_pinned_url_and_headers(
                        url, pinned_ip, merged_hdrs
                    )
                    sess_key = f"direct:{'https' if is_https else 'http'}:{orig_host}:{pinned_ip}"
                    req_proxies = None
                if cancel_event is not None:
                    resp = execute_cancellable_request(
                        method_up,
                        req_url,
                        headers=req_hdrs,
                        params=params,
                        proxies=req_proxies,
                        orig_host="" if use_proxy else orig_host,
                        is_https=False if use_proxy else is_https,
                        timeout=attempt_timeout,
                        allow_redirects=False,
                        cancel_event=cancel_event,
                        trust_env=False,
                        stream=True,
                        **kwargs,
                    )
                else:
                    if use_proxy:
                        sess = _get_thread_session(key="proxy", trust_env=False, proxy_fingerprint=px_fp)
                    else:
                        sess = _get_thread_session(
                            key=sess_key, orig_host=orig_host, is_https=is_https, trust_env=False
                        )
                    resp = sess.request(
                        method_up,
                        req_url,
                        headers=req_hdrs,
                        params=params,
                        proxies=req_proxies,
                        timeout=attempt_timeout,
                        allow_redirects=False,
                        stream=True,
                        **kwargs,
                    )
                scope.attach_response(resp)
        except requests.exceptions.ConnectTimeout as exc:
            if not use_proxy and ip_idx + 1 < len(candidates) and ip_idx < 2:
                ip_idx += 1
                _rewind_files()
                continue
            if is_get_like and attempts <= eff_retries:
                delay = _RETRY_BACKOFF_SCHEDULE[min(attempts - 1, len(_RETRY_BACKOFF_SCHEDULE) - 1)]
                delay += random.uniform(0.0, 0.25)
                if deadline is not None and time.time() + delay >= deadline:
                    raise RuntimeError(_translate_request_exception(exc, url)) from exc
                _sleep_cancel(delay)
                continue
            raise RuntimeError(_translate_request_exception(exc, url)) from exc
        except requests.exceptions.ReadTimeout as exc:
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("已取消云端请求") from exc
            if not is_get_like:
                raise RuntimeError(
                    "云端提交请求读取超时（结果未知，为避免重复扣费未自动重发，请先核对中转站调用记录）。"
                ) from exc
            if attempts <= eff_retries:
                delay = _RETRY_BACKOFF_SCHEDULE[min(attempts - 1, len(_RETRY_BACKOFF_SCHEDULE) - 1)]
                delay += random.uniform(0.0, 0.25)
                if deadline is not None and time.time() + delay >= deadline:
                    raise RuntimeError(_translate_request_exception(exc, url)) from exc
                _sleep_cancel(delay)
                continue
            raise RuntimeError(_translate_request_exception(exc, url)) from exc
        except requests.exceptions.InvalidSchema as exc:
            raise RuntimeError(_translate_request_exception(exc, url)) from exc
        except _RETRYABLE_NET_ERRORS as exc:
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("已取消云端请求") from exc
            reset_thread_session(
                "proxy"
                if use_proxy
                else f"direct:{'https' if url.lower().startswith('https') else 'http'}:{urllib.parse.urlsplit(url).hostname or ''}:{pinned_ip}"
            )
            exc_low = str(exc).lower()
            pre_send = "newconnectionerror" in exc_low or "connection refused" in exc_low or "failed to establish" in exc_low
            if not use_proxy and pre_send and ip_idx + 1 < len(candidates) and ip_idx < 2:
                ip_idx += 1
                _rewind_files()
                continue
            if is_get_like and attempts <= eff_retries:
                delay = _RETRY_BACKOFF_SCHEDULE[min(attempts - 1, len(_RETRY_BACKOFF_SCHEDULE) - 1)]
                delay += random.uniform(0.0, 0.25)
                if deadline is not None and time.time() + delay >= deadline:
                    raise RuntimeError(_translate_request_exception(exc, url)) from exc
                _sleep_cancel(delay)
                continue
            raise RuntimeError(_translate_request_exception(exc, url)) from exc
        except requests.RequestException as exc:
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("已取消云端请求") from exc
            raise RuntimeError(_translate_request_exception(exc, url)) from exc

        code = resp.status_code
        iso_sess = getattr(resp, "_naiwa_isolated_sess", None)

        def _release_resp() -> None:
            try:
                resp.close()
            except Exception:
                pass
            _close_session_safely(iso_sess)

        # Retry explicit 429 respecting Retry-After (POST strictly capped at min(2, max_retries))
        if code == 429:
            retry_after = parse_retry_after(resp.headers.get("Retry-After"))
            if is_get_like and attempts <= eff_retries:
                delay = retry_after if retry_after is not None else _RETRY_BACKOFF_SCHEDULE[min(attempts - 1, len(_RETRY_BACKOFF_SCHEDULE) - 1)]
                delay = min(15.0, delay + random.uniform(0.0, 0.3))
                if deadline is None or time.time() + delay < deadline:
                    _release_resp()
                    _sleep_cancel(delay)
                    continue
            elif (not is_get_like) and post_429_used < max_429_for_post:
                post_429_used += 1
                delay = retry_after if retry_after is not None else _RETRY_BACKOFF_SCHEDULE[post_429_used - 1]
                delay = min(10.0, delay + random.uniform(0.0, 0.3))
                if deadline is None or time.time() + delay < deadline:
                    _release_resp()
                    _rewind_files()
                    _sleep_cancel(delay)
                    continue

        if is_get_like and code in RETRYABLE_GET_STATUSES and attempts <= eff_retries:
            delay = _RETRY_BACKOFF_SCHEDULE[min(attempts - 1, len(_RETRY_BACKOFF_SCHEDULE) - 1)]
            delay += random.uniform(0.0, 0.25)
            if deadline is None or time.time() + delay < deadline:
                _release_resp()
                _sleep_cancel(delay)
                continue

        if (
            is_get_like
            and code == 404
            and allow_404_grace_sec > 0
            and grace_404_count < 4
            and (time.time() - t_origin) < allow_404_grace_sec
            and attempts <= eff_retries
        ):
            grace_404_count += 1
            delay = min(2.0, 0.6 * grace_404_count)
            if deadline is None or time.time() + delay < deadline:
                _release_resp()
                _sleep_cancel(delay)
                continue

        # Stream mode: do NOT consume body; collect header trace IDs only
        if caller_stream:
            traces = extract_trace_ids(resp.headers, None)
            return HttpAttemptResult(
                response=resp,
                trace_ids=traces,
                attempts=attempts,
                used_proxy=use_proxy,
                pinned_ip=pinned_ip,
            )

        # Non-streaming mode: strictly decode bounded raw wire stream (`decode_content=False`)
        wall_rem = (max(0.05, deadline - time.time()) if deadline is not None else None)
        if deadline is not None and time.time() >= deadline:
            _release_resp()
            raise RuntimeError(_translate_request_exception(TimeoutError("deadline exceeded"), url))
        try:
            decoded_bytes = decode_response_content(
                resp,
                max_decompressed_bytes=max_decompressed_bytes,
                idle_timeout=min(eff_idle, attempt_timeout[1]),
                wall_timeout=wall_rem,
                cancel_event=cancel_event,
            )
            # Populate cached body so downstream resp.content / resp.text / resp.json() stay compatible
            resp._content = decoded_bytes
            resp._content_consumed = True
            setattr(resp, "_naiwa_decoded", True)
        except InterruptedError:
            _release_resp()
            raise
        except TimeoutError as exc:
            _release_resp()
            if not is_get_like:
                raise RuntimeError(
                    "云端提交请求读取超时（结果未知，为避免重复扣费未自动重发，请先核对中转站调用记录）。"
                ) from exc
            raise RuntimeError(_translate_request_exception(exc, url)) from exc
        except RuntimeError:
            _release_resp()
            raise
        finally:
            if iso_sess is not None:
                _close_session_safely(iso_sess)
            try:
                resp.close()
            except Exception:
                pass

        parsed_body: Any = None
        ctype = str((resp.headers or {}).get("Content-Type") or "")
        if "json" in ctype.lower() and decoded_bytes:
            try:
                parsed_body = json.loads(decode_bytes_with_charset(decoded_bytes, ctype))
            except (ValueError, RecursionError):
                parsed_body = None
        traces = extract_trace_ids(resp.headers, parsed_body)
        return HttpAttemptResult(
            response=resp,
            trace_ids=traces,
            attempts=attempts,
            used_proxy=use_proxy,
            pinned_ip=pinned_ip,
        )


def _redact_nested_value(value: Any, extra_secrets: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return redact_text(value, extra_secrets=extra_secrets)
    if isinstance(value, dict):
        return {str(k): _redact_nested_value(v, extra_secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_nested_value(v, extra_secrets) for v in value]
    if isinstance(value, tuple):
        return [_redact_nested_value(v, extra_secrets) for v in value]
    return value


def append_cloud_audit_record(
    data_dir: Path | None,
    record: dict[str, Any],
    *,
    extra_secrets: tuple[str, ...] = (),
) -> None:
    """Thread-safely append a recursively redacted JSONL audit entry for refund traceability."""
    if data_dir is None:
        return
    try:
        logs_dir = Path(data_dir) / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        audit_path = logs_dir / "cloud_audit.jsonl"
        payload = dict(record)
        payload.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        # Redact strings BEFORE JSON escaping so secrets containing `"` or `\` never escape redaction
        clean_payload = _redact_nested_value(payload, extra_secrets)
        raw = json.dumps(clean_payload, ensure_ascii=False)
        redacted = redact_text(raw, extra_secrets=extra_secrets)
        with _AUDIT_LOCK:
            with open(audit_path, "a", encoding="utf-8") as fh:
                fh.write(redacted + "\n")
    except OSError:
        pass
