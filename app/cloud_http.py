"""Shared cloud HTTP transport, proxy/DNS/TLS handling, auth signing & anti-double-charge policy.

Provides a single reusable foundation for image generation, video generation,
connectivity probes, and safe media downloads without duplicating proxy, SSRF,
redirect, header-stripping, or error-unwrapping logic across adapters.
"""

from __future__ import annotations

import base64
import contextlib
import email.utils
import fnmatch
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import os
import random
import re
import socket
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import requests
from requests.adapters import HTTPAdapter

from app.logging_setup import redact_text

_log = logging.getLogger("naiwa.cloud_http")

DEFAULT_USER_AGENT = "NaiwaStudio/2.0 (CloudClient)"
SENSITIVE_HEADERS_LOWER: frozenset[str] = frozenset(
    {
        "authorization",
        "x-api-key",
        "api-key",
        "x-goog-api-key",
        "x-key",
        "x-token",
        "x-auth-token",
        "x-access-token",
        "cf-access-client-id",
        "cf-access-client-secret",
        "mj-api-secret",
        "x-secret",
        "x-cashu",
        "apikey",
        "proxy-authorization",
        "cookie",
        "set-cookie",
    }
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
_IPV4_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$", re.IGNORECASE)
_RETRY_BACKOFF_SCHEDULE: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0, 5.0)
_TRUSTSTORE_LOCK = threading.Lock()
_TRUSTSTORE_INJECTED = False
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
    "web_risk_control_message_reject_generation",
)
_RETRYABLE_NET_ERRORS = (
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.SSLError,
)
_SAFE_QUERY_KEYS = frozenset({"api-version", "key"})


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


def _normalize_proxy_scheme(raw_proxy: str) -> str:
    val = (raw_proxy or "").strip()
    if not val:
        return ""
    if "://" not in val:
        val = f"http://{val}"
    # Isolate userinfo BEFORE splitting `/` so passwords with `/`, `#`, `?`, `@` never truncate host!
    scheme_part, rest = val.split("://", 1)
    scheme = scheme_part.lower()
    if scheme in ("socks", "socks5"):
        scheme = "socks5h"
    elif scheme == "socks4":
        scheme = "socks4a"
    if "@" in rest:
        userinfo, after_at = rest.rsplit("@", 1)
        if "/" in after_at:
            hostport, tail = after_at.split("/", 1)
            path_q = "/" + tail
        else:
            hostport, path_q = after_at, ""
        if ":" in userinfo:
            user, pwd = userinfo.split(":", 1)
            user_enc = urllib.parse.quote(urllib.parse.unquote(user), safe="")
            pwd_enc = urllib.parse.quote(urllib.parse.unquote(pwd), safe="")
            authority = f"{user_enc}:{pwd_enc}@{hostport}"
        else:
            user_enc = urllib.parse.quote(urllib.parse.unquote(userinfo), safe="")
            authority = f"{user_enc}@{hostport}"
    else:
        if "/" in rest:
            authority, tail = rest.split("/", 1)
            path_q = "/" + tail
        else:
            authority, path_q = rest, ""
    return f"{scheme}://{authority}{path_q}"


def _host_matches_bypass(host: str, bypass_entries: list[str]) -> bool:
    low_host = (host or "").strip().lower()
    if low_host.startswith("[") and "]" in low_host:
        low_host = low_host[1 : low_host.index("]")]
    elif low_host.count(":") == 1:
        low_host = low_host.split(":", 1)[0]
    if not low_host:
        return False
    host_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        host_ip = ipaddress.ip_address(low_host)
    except ValueError:
        host_ip = None

    for raw in bypass_entries:
        entry = raw.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        if entry == "<local>":
            if (host_ip is None and "." not in low_host) or low_host in ("localhost", "127.0.0.1", "::1"):
                return True
            continue
        if "/" in entry and host_ip is not None:
            try:
                if host_ip in ipaddress.ip_network(entry, strict=False):
                    return True
            except ValueError:
                pass
            continue
        if entry.startswith("."):
            if low_host == entry[1:] or low_host.endswith(entry):
                return True
        elif "*" in entry:
            if fnmatch.fnmatch(low_host, entry):
                return True
        elif low_host == entry or low_host.endswith(f".{entry}"):
            return True
    return False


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
            _fields_ = [
                ("dwAccessType", wt.DWORD),
                ("lpszProxy", wt.LPWSTR),
                ("lpszProxyBypass", wt.LPWSTR),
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
                    raw_px = str(info.lpszProxy).split(";", 1)[0].strip()
                    if raw_px and raw_px.upper() != "DIRECT":
                        norm = _normalize_proxy_scheme(raw_px)
                        if norm:
                            return {"http": norm, "https": norm}
            finally:
                if info.lpszProxy:
                    kernel32.GlobalFree(ctypes.cast(info.lpszProxy, wt.HGLOBAL))
                if info.lpszProxyBypass:
                    kernel32.GlobalFree(ctypes.cast(info.lpszProxyBypass, wt.HGLOBAL))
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
    parsed_target = urllib.parse.urlsplit(url)
    bypass_list = [x for x in str(proxy_override or "").split(";") if x.strip()]
    if parsed_target.hostname and _host_matches_bypass(parsed_target.hostname, bypass_list):
        return {}

    proxies: dict[str, str] = {}
    if "=" in server_str:
        for part in server_str.split(";"):
            part = part.strip()
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            k_low = k.strip().lower()
            raw_v = v.strip()
            if k_low == "socks" and raw_v and "://" not in raw_v:
                raw_v = f"socks5h://{raw_v}"
            norm_v = _normalize_proxy_scheme(raw_v)
            if not norm_v:
                continue
            if k_low in ("http", "https"):
                # Windows registry `https=host:port` means HTTP CONNECT tunnel, not TLS-to-proxy
                if norm_v.startswith("https://") and not raw_v.lower().startswith("https://"):
                    norm_v = "http://" + norm_v[len("https://") :]
                proxies[k_low] = norm_v
            elif k_low == "socks":
                proxies.setdefault("http", norm_v)
                proxies.setdefault("https", norm_v)
    else:
        norm = _normalize_proxy_scheme(server_str)
        if norm:
            proxies["http"] = norm
            proxies["https"] = norm
    return proxies


def resolve_proxy_config(url: str) -> dict[str, str]:
    """Return normalized proxy dict from explicit env vars or Windows registry/PAC (never calls urllib registry shortcut)."""
    no_proxy_raw = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    parsed_target = urllib.parse.urlsplit(url)
    if no_proxy_raw and parsed_target.hostname:
        if _host_matches_bypass(parsed_target.hostname, no_proxy_raw.split(",")):
            return {}

    env_map = {k.lower(): v for k, v in os.environ.items() if v}
    out: dict[str, str] = {}
    all_px = _normalize_proxy_scheme(str(env_map.get("all_proxy") or ""))
    http_px = _normalize_proxy_scheme(str(env_map.get("http_proxy") or ""))
    https_px = _normalize_proxy_scheme(str(env_map.get("https_proxy") or ""))
    if http_px or all_px:
        out["http"] = http_px or all_px
    if https_px or all_px:
        out["https"] = https_px or all_px
    if not out:
        out.update(_read_windows_registry_proxies(url))
    return out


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
    """Parse standard IPv4/IPv6 plus legacy non-standard IPv4 forms (hex, octal, decimal, shorthand)."""
    raw = (host or "").strip().strip("[]").rstrip(".")
    if not raw:
        return None
    try:
        return ipaddress.ip_address(raw)
    except ValueError:
        pass
    # Handle integer / hex / octal / shorthand IPv4 notations accepted by OS resolvers (inet_aton rules)
    parts = raw.split(".")
    if 1 <= len(parts) <= 4 and all(parts):
        vals: list[int] = []
        ok = True
        for p in parts:
            pl = p.lower()
            try:
                if pl.startswith("0x") and len(pl) > 2:
                    vals.append(int(pl, 16))
                elif pl.startswith("0") and len(pl) > 1 and all(ch in "01234567" for ch in pl):
                    vals.append(int(pl, 8))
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
    low = (hostname or "").strip().rstrip(".").lower()
    if not low or ".." in low:
        return False
    for suffix in (".local", ".ts.net"):
        if low.endswith(suffix):
            prefix = low[: -len(suffix)]
            return bool(prefix and _IPV4_LABEL_RE.match(prefix))
    return False


def is_private_lan_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True ONLY for RFC1918 / CGNAT 100.64/10 / ULA fc00::/7; NEVER loopback/metadata/0.0.0.0/8/fec0::/10/Fake-IP."""
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None:
        ip_obj = mapped
    if ip_obj.is_multicast or ip_obj.is_unspecified or ip_obj.is_loopback or ip_obj.is_link_local:
        return False
    if isinstance(ip_obj, ipaddress.IPv4Address):
        if ip_obj in _THIS_NET_V4 or ip_obj in _LINK_LOCAL_V4 or ip_obj in _FAKE_IP_V4:
            return False
        if ip_obj in _CGNAT_NET:
            return True
        return any(ip_obj in net for net in _RFC1918_NETS)
    if ip_obj in _LINK_LOCAL_V6 or ip_obj in _SITE_LOCAL_V6:
        return False
    if ip_obj.sixtofour is not None or ip_obj.teredo is not None:
        return False
    if ip_obj in _NAT64_NET or ip_obj in _NAT64_LOCAL_NET:
        return False
    return ip_obj in _ULA_V6


def _is_ip_allowed(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_loopback: bool,
    allow_private_lan: bool,
) -> bool:
    # Unwrap IPv4-mapped IPv6 (`::ffff:a.b.c.d`)
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None:
        ip_obj = mapped

    # Handle NAT64 `64:ff9b::/96` & `64:ff9b:1::/48` by inspecting embedded low 32-bit IPv4
    if isinstance(ip_obj, ipaddress.IPv6Address):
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
        if ip_obj in _LINK_LOCAL_V4 or ip_obj in _THIS_NET_V4 or ip_obj in _FAKE_IP_V4:
            return False
    if ip_obj.is_loopback:
        return bool(allow_loopback)
    if allow_private_lan and is_private_lan_ip(ip_obj):
        return True
    if ip_obj.is_reserved or ip_obj.is_private or not ip_obj.is_global:
        return False
    return True


def _is_localhost_name(host: str) -> bool:
    low = (host or "").strip().rstrip(".").lower()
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
    """Strictly validate target URL BEFORE proxy routing (blocks SSRF literals, localhost, control chars, userinfo, :0)."""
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
    if parsed.username is not None or parsed.password is not None:
        return False, "接口地址不允许包含内嵌账号密码。"
    if port == 0:
        return False, "接口地址不允许使用端口 0。"
    host = (parsed.hostname or "").strip().rstrip(".")
    if not host:
        return False, "接口地址缺少有效主机名。"
    low_host = host.lower()
    if low_host in (".local", ".ts.net") or low_host.startswith("."):
        return False, "接口地址主机名不合法。"
    if _is_localhost_name(low_host):
        if allow_loopback:
            return True, ""
        return False, "已拦截指向本机回环地址（localhost）的请求。"
    literal_ip = _parse_literal_ip_strict(host)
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
    host = (parsed.hostname or "").strip().rstrip(".")
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)

    if _is_localhost_name(host):
        return UrlResolutionResult(status="ALLOWED_IPS", ips=["127.0.0.1"])

    literal_ip = _parse_literal_ip_strict(host)
    if literal_ip is not None:
        return UrlResolutionResult(status="ALLOWED_IPS", ips=[str(literal_ip)])

    resolver = getaddrinfo_fn if getaddrinfo_fn is not None else socket.getaddrinfo
    try:
        infos = resolver(host, port, type=socket.SOCK_STREAM)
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
        unwrapped = getattr(ip_obj, "ipv4_mapped", None) or ip_obj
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
    """Decide `(use_proxy, candidate_ips, block_reason)` with strict pre-proxy SSRF validation."""
    ok, reason = validate_target_url(url, allow_loopback=allow_loopback, allow_private_lan=allow_private_lan)
    if not ok:
        return False, [], reason
    use_proxy = should_use_proxy(url)
    # Honor direct resolve_safe_public_ips / custom resolver first (preserves mocked or resolved IPs!)
    if getaddrinfo_fn is None:
        resolver_fn = ip_resolver if ip_resolver is not None else resolve_safe_public_ips
        direct_ips = _call_ip_resolver_compat(
            resolver_fn,
            url,
            allow_loopback=allow_loopback,
            allow_private_lan=allow_private_lan,
        )
        if direct_ips:
            return use_proxy, direct_ips, ""
    res = resolve_url_safety(
        url,
        allow_loopback=allow_loopback,
        allow_private_lan=allow_private_lan,
        getaddrinfo_fn=getaddrinfo_fn,
    )
    if res.status == "BLOCKED":
        return False, [], res.reason or "云端接口地址未通过安全校验（已拦截非法或内网地址）。"
    if res.status in ("FAKE_IP_PROXY_ONLY", "DNS_FAILED"):
        if use_proxy:
            return True, [""], ""
        return False, [], res.reason or "云端域名解析失败且未配置代理。"
    return use_proxy, res.ips, ""


def is_loopback_host(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").strip().lower()
    except ValueError:
        return False
    if not host:
        return False
    if host in ("127.0.0.1", "localhost", "::1"):
        return True
    try:
        ip_obj = ipaddress.ip_address(host)
        ip_obj = getattr(ip_obj, "ipv4_mapped", None) or ip_obj
        return bool(ip_obj.is_loopback)
    except ValueError:
        return False


def normalized_origin_key(url: str) -> tuple[str, str, int]:
    """Normalize `(scheme, hostname, effective_port)` so explicit `:443` / `:80` match default origins."""
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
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
    """Drop all known auth/secret headers except those explicitly allowed in `keep_headers`."""
    if not headers:
        return {}
    keep_low = {h.lower() for h in keep_headers}
    return {
        k: v
        for k, v in headers.items()
        if (k.lower() not in SENSITIVE_HEADERS_LOWER) or (k.lower() in keep_low)
    }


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

    # Fix mobile auto-capitalized schemes (`Https://...`)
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

    # Preserve non-empty fragments verbatim so strict validators reject them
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
        # Deduplicate accidental `/v1/v1` segments
        path = re.sub(r"(/v1)(?:/v1)+$", r"\1", path, flags=re.IGNORECASE)
        path = re.sub(r"(/v1)/v1(?=/|$)", r"\1", path, flags=re.IGNORECASE)
    else:
        path = path.rstrip("/")

    norm = urllib.parse.urlunsplit((scheme, netloc, path, parsed.query, ""))
    return norm, is_exact


def build_endpoint_url(base_url: str, endpoint_suffix: str, *, exact_url: bool = False) -> str:
    """Safely join `base_url` and `endpoint_suffix`, preventing `/v1/v1` or `//` while keeping query params."""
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
    base_path = re.sub(r"/{2,}", "/", parts.path).rstrip("/")
    low_base = base_path.lower()
    low_suf = suffix.lower()

    # Deduplicate accidental `/v1/v1` or `/v1beta/v1beta` segments
    if not is_exact:
        pass
    # If base already ends with the full endpoint suffix, keep as-is
    if low_base.endswith(low_suf):
        final_path = base_path
    else:
        # Generic version-prefix deduplication (`/v1/`, `/v1beta/`, `/v2/`, `/api/v1/`, `/api/v3/`, etc.)
        ver_match = re.match(r"^((?:/api)?/v\d+(?:(?:alpha|beta)\d*)?)(/.*)$", suffix, flags=re.IGNORECASE)
        if ver_match:
            ver_prefix, rest_suf = ver_match.group(1), ver_match.group(2)
            low_ver = ver_prefix.lower()
            if low_base.endswith(low_ver):
                final_path = f"{base_path}{rest_suf}"
            elif low_ver == "/v1" and re.search(r"/v\d+(?:(?:alpha|beta)\d*)?$", low_base):
                final_path = f"{base_path}{rest_suf}"
            else:
                final_path = f"{base_path}{suffix}"
        else:
            final_path = f"{base_path}{suffix}"

    final_path = re.sub(r"/{2,}", "/", final_path)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, final_path, parts.query, ""))


def split_key_pool(api_key: str, key_pool_mode: str = "client_rotate") -> list[str]:
    """Handle comma-separated multi-keys per FIX-4 dual mode (`client_rotate` vs `raw_passthrough`)."""
    raw = (api_key or "").strip()
    if not raw:
        return []
    if (key_pool_mode or "client_rotate").strip().lower() == "raw_passthrough":
        return [raw]
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    return parts or [raw]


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
    """Compute LiblibAI OpenAPI HMAC-SHA1 query signature per FIX-1 (URL-safe Base64, strip trailing `=`)."""
    clean_uri = (uri or "").strip()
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
    base_low = (api_base or "").strip().lower()
    model_low = (model or "").strip().lower()
    parsed = urllib.parse.urlsplit(base_low) if "://" in base_low else None
    host_low = (parsed.hostname or "") if parsed else ""
    path_low = (parsed.path or "") if parsed else ""
    port = None
    if parsed is not None:
        try:
            port = parsed.port
        except ValueError:
            port = None
    # 1. OpenAI compatible-mode endpoints MUST stay on OpenAI edits/generations (e.g. DashScope /compatible-mode/v1)
    if "/compatible-mode" in path_low:
        return "openai_edits" if ("edit" in model_low or "image-1" in model_low or "gpt-image" in model_low) else "openai_generations"
    # 2. Regional / global BFL Flux
    if host_low == "bfl.ai" or host_low.endswith(".bfl.ai") or ("flux-kontext" in model_low and "fal" not in host_low and "openai" not in host_low):
        return "bfl_flux"
    # 3. Fal Queue
    if host_low == "fal.run" or host_low.endswith(".fal.run") or host_low == "fal.ai" or host_low.endswith(".fal.ai"):
        return "fal_queue"
    # 4. Pollinations
    if host_low == "pollinations.ai" or host_low.endswith(".pollinations.ai"):
        return "pollinations"
    # 5. ComfyUI (:8188 or /prompt path)
    if port == 8188 or path_low.rstrip("/").endswith("/prompt"):
        return "comfyui"
    # 6. Gemini native (only official Google endpoint or explicit gemini-*-image without relay /v1)
    if host_low == "generativelanguage.googleapis.com" or (
        "gemini" in model_low and "image" in model_low and "/v1" not in path_low and "openrouter" not in host_low
    ):
        return "gemini_native"
    # 7. DashScope native (non-compatible-mode)
    if (host_low == "dashscope.aliyuncs.com" or host_low == "dashscope-intl.aliyuncs.com" or host_low.endswith(".maas.aliyuncs.com")) and "/compatible-mode" not in path_low:
        return "dashscope_image"
    # 8. Chat-completions image wrapper detection
    if path_low.rstrip("/").endswith("/chat/completions") or "openrouter.ai" in host_low:
        return "openai_chat"
    if "dall-e-2" in model_low or "gpt-image" in model_low or "qwen-image" in model_low:
        return "openai_edits"
    if "imagen" in model_low or "dall-e-3" in model_low:
        return "openai_generations"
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
    if eff == "pruna_model":
        return "pruna_model"
    return "bearer"


def is_cloud_key_optional(
    api_base: str = "",
    model: str = "",
    protocol: str = "auto",
    auth_mode: str = "auto",
) -> bool:
    """Single source of truth: True when cloud image channel can operate without an API key."""
    eff_auth = (auth_mode or "auto").strip().lower()
    if eff_auth == "none":
        return True
    eff_proto = resolve_cloud_image_protocol(api_base, model, protocol)
    return eff_proto in ("pollinations", "comfyui")


def is_video_key_optional(auth_mode: str = "auto") -> bool:
    """Single source of truth: True when cloud video channel explicitly disables auth."""
    return (auth_mode or "auto").strip().lower() == "none"


def build_auth_headers_and_params(
    api_key: str,
    *,
    auth_mode: str = "bearer",
    model: str = "",
    extra_headers: dict[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Build `(headers, query_params)` across all surveyed auth dialects."""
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
        headers.update(extra_headers)
    return headers, params


def apply_tunnel_headers(
    url: str,
    headers: dict[str, str] | None,
    *,
    cf_access_id: str = "",
    cf_access_secret: str = "",
) -> dict[str, str]:
    """Attach anti-interstitial / Cloudflare Access headers when targeting known tunnel domains."""
    out = dict(headers) if headers else {}
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host.endswith(".ngrok-free.app") or host.endswith(".ngrok.io") or host.endswith(".ngrok-free.dev"):
        out.setdefault("ngrok-skip-browser-warning", "true")
    if host.endswith(".loca.lt"):
        out.setdefault("bypass-tunnel-reminder", "true")
    eff_cf_id = (cf_access_id or os.environ.get("NAIWA_CF_ACCESS_CLIENT_ID") or "").strip()
    eff_cf_sec = (cf_access_secret or os.environ.get("NAIWA_CF_ACCESS_CLIENT_SECRET") or "").strip()
    if eff_cf_id and eff_cf_sec:
        out.setdefault("CF-Access-Client-Id", eff_cf_id)
        out.setdefault("CF-Access-Client-Secret", eff_cf_sec)
    return out


class CancellableRequestScope:
    """Watches a `threading.Event` and immediately closes active sockets/responses on cancel."""

    def __init__(self, cancel_event: threading.Event | None) -> None:
        self._cancel_event = cancel_event
        self._lock = threading.Lock()
        self._active_resp: requests.Response | None = None
        self._done = threading.Event()
        self._watcher: threading.Thread | None = None

    def attach_response(self, resp: requests.Response) -> None:
        with self._lock:
            self._active_resp = resp
            cancelled = bool(self._cancel_event and self._cancel_event.is_set())
        if cancelled:
            self._force_close(resp)

    @staticmethod
    def _force_close(resp: requests.Response) -> None:
        try:
            raw = getattr(resp, "raw", None)
            if raw is not None:
                fp = getattr(raw, "_fp", None)
                sock = getattr(getattr(fp, "fp", None), "raw", None)
                if sock is not None and hasattr(sock, "_sock") and sock._sock is not None:
                    try:
                        sock._sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                raw.close()
        except Exception:
            pass
        try:
            resp.close()
        except Exception:
            pass

    def _watch_loop(self) -> None:
        assert self._cancel_event is not None
        while not self._done.is_set():
            if self._cancel_event.wait(timeout=0.05):
                with self._lock:
                    resp = self._active_resp
                if resp is not None:
                    self._force_close(resp)
                return

    def __enter__(self) -> "CancellableRequestScope":
        if self._cancel_event is not None:
            self._watcher = threading.Thread(target=self._watch_loop, name="naiwa-http-cancel", daemon=True)
            self._watcher.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._done.set()
        if self._watcher is not None and self._watcher.is_alive():
            self._watcher.join(timeout=0.2)


class PinnedIPAdapter(HTTPAdapter):
    """HTTPAdapter pinning TLS SNI and hostname verification to `orig_host`."""

    def __init__(self, orig_host: str, is_https: bool, **kwargs: Any) -> None:
        self._orig_host = orig_host
        self._is_https = is_https
        kwargs.setdefault("pool_connections", 8)
        kwargs.setdefault("pool_maxsize", 16)
        super().__init__(**kwargs)

    def init_poolmanager(self, connections: int, maxsize: int, block: bool = False, **pool_kwargs: Any) -> None:
        if self._is_https:
            pool_kwargs["assert_hostname"] = self._orig_host
            pool_kwargs["server_hostname"] = self._orig_host
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)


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


_MAX_THREAD_SESSIONS = 16


def _get_thread_session(*, key: str, orig_host: str = "", is_https: bool = False, trust_env: bool = False) -> requests.Session:
    from collections import OrderedDict

    pool = getattr(_THREAD_LOCAL, "sessions", None)
    if not isinstance(pool, OrderedDict):
        pool = OrderedDict(pool or {})
        setattr(_THREAD_LOCAL, "sessions", pool)
    sess = pool.get(key)
    if sess is not None:
        pool.move_to_end(key)
        return sess
    while len(pool) >= _MAX_THREAD_SESSIONS:
        _old_k, old_s = pool.popitem(last=False)
        try:
            old_s.close()
        except Exception:
            pass
    sess = requests.Session()
    sess.trust_env = trust_env
    if orig_host:
        scheme_key = "https://" if is_https else "http://"
        sess.mount(scheme_key, PinnedIPAdapter(orig_host, is_https=is_https))
    else:
        adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
    pool[key] = sess
    return sess


def reset_thread_session(key: str | None = None) -> None:
    pool: dict[str, requests.Session] | None = getattr(_THREAD_LOCAL, "sessions", None)
    if not pool:
        return
    if key is None:
        for s in list(pool.values()):
            try:
                s.close()
            except Exception:
                pass
        pool.clear()
        return
    sess = pool.pop(key, None)
    if sess is not None:
        try:
            sess.close()
        except Exception:
            pass


def _make_isolated_session(*, orig_host: str = "", is_https: bool = False, trust_env: bool = False) -> requests.Session:
    """Create a fresh isolated Session (safe for cross-thread cancellable HTTP calls)."""
    sess = requests.Session()
    sess.trust_env = trust_env
    if orig_host:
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
    """Execute an HTTP request on an isolated Session so `cancel_event` aborts TTFB waits cleanly in <200ms."""
    if cancel_event is None:
        sess = _make_isolated_session(orig_host=orig_host, is_https=is_https, trust_env=trust_env)
        try:
            return sess.request(method, url, headers=headers, proxies=proxies, **kwargs)
        finally:
            try:
                sess.close()
            except Exception:
                pass
    if cancel_event.is_set():
        raise InterruptedError("已取消云端请求")
    sess = _make_isolated_session(orig_host=orig_host, is_https=is_https, trust_env=trust_env)
    req_box: dict[str, Any] = {}
    req_done = threading.Event()
    aborted = threading.Event()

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
                try:
                    sess.close()
                except Exception:
                    pass
            req_done.set()

    req_th = threading.Thread(target=_do_req, name="naiwa-http-req", daemon=True)
    req_th.start()
    while not req_done.wait(timeout=0.04):
        if cancel_event.is_set():
            aborted.set()
            # Force-close session pools/adapters so blocked sockets abort promptly
            try:
                for adapter in list(sess.adapters.values()):
                    pm = getattr(adapter, "poolmanager", None)
                    if pm is not None:
                        pm.clear()
            except Exception:
                pass
            raise InterruptedError("已取消云端请求")
    if "exc" in req_box:
        try:
            sess.close()
        except Exception:
            pass
        if cancel_event.is_set():
            raise InterruptedError("已取消云端请求") from req_box["exc"]
        raise req_box["exc"]
    resp = req_box["resp"]
    # Keep session close tied gently to GC/response close (do not close before caller reads content if streamed)
    if not kwargs.get("stream"):
        try:
            sess.close()
        except Exception:
            pass
    return resp


def decode_response_content(resp: requests.Response, *, max_decompressed_bytes: int = 32 * 1024 * 1024) -> bytes:
    """Return response bytes, transparently decoding `br`/`zstd`/`gzip` with streaming size cap & magic check."""
    enc = (resp.headers.get("Content-Encoding") or "").strip().lower()
    raw = resp.content
    if not raw:
        return raw
    if enc == "br":
        # Avoid double-decompressing if urllib3 already decoded it
        try:
            stripped = raw.lstrip()
            if stripped[:1] in (b"{", b"[", b"<"):
                return raw
            import brotli  # type: ignore[import-not-found]

            decomp = brotli.Decompressor()
            out = decomp.process(raw)
            if len(out) > max_decompressed_bytes:
                raise RuntimeError("响应解压后体积超出安全上限（32 MB）。")
            return out
        except ImportError:
            return raw
        except RuntimeError:
            raise
        except Exception:
            return raw
    if enc == "zstd":
        # Zstd frame magic is 0xFD2FB528 little-endian: b"\x28\xb5\x2f\xfd"
        if not raw.startswith(b"\x28\xb5\x2f\xfd"):
            return raw
        try:
            import zstandard  # type: ignore[import-not-found]

            dctx = zstandard.ZstdDecompressor()
            chunks: list[bytes] = []
            total = 0
            with dctx.stream_reader(io.BytesIO(raw)) as reader:
                while True:
                    chunk = reader.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_decompressed_bytes:
                        raise RuntimeError("响应 Zstd 解压后体积超出安全上限（32 MB）。")
                    chunks.append(chunk)
            return b"".join(chunks)
        except ImportError:
            return raw
        except RuntimeError:
            raise
        except Exception:
            return raw
    if enc == "gzip":
        if not raw.startswith(b"\x1f\x8b"):
            return raw
        try:
            import gzip

            chunks = []
            total = 0
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                while True:
                    chunk = gz.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_decompressed_bytes:
                        raise RuntimeError("响应 Gzip 解压后体积超出安全上限（32 MB）。")
                    chunks.append(chunk)
            return b"".join(chunks)
        except RuntimeError:
            raise
        except Exception:
            return raw
    return raw


def parse_retry_after(value: str | None) -> float | None:
    """Parse HTTP `Retry-After` header (integer seconds or HTTP-Date) into wait seconds."""
    if not value:
        return None
    clean = str(value).strip()
    if not clean:
        return None
    try:
        secs = float(clean)
        return max(0.0, min(60.0, secs))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(clean)
        return max(0.0, min(60.0, dt.timestamp() - time.time()))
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


def _extract_nested_error_msg(payload: Any) -> str:
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            for k in ("message", "msg", "detail", "code", "type"):
                v = err.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
        elif isinstance(err, str) and err.strip():
            return err.strip()
        errs = payload.get("errors")
        if isinstance(errs, list) and errs:
            first = errs[0]
            if isinstance(first, dict):
                v = first.get("message") or first.get("msg")
                if v:
                    return str(v).strip()
            elif isinstance(first, str) and first.strip():
                return first.strip()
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
    return ""


def _classify_error_category(status_code: int, message: str, *, html_waf: bool = False) -> tuple[str, bool]:
    low = (message or "").lower()
    if status_code == 410 or "deprecated_model_key" in low:
        return "deprecated", False
    if html_waf or "cloudflare" in low or "err_ngrok_6024" in low or "just a moment" in low:
        return "network", False
    if status_code == 429 or "rate limit" in low or "too many requests" in low or "上游负载已饱和" in message:
        return "rate_limit", True
    if status_code == 402 or "余额不足" in message or "额度已用尽" in message or "预扣费失败" in message or "insufficient_quota" in low:
        return "billing", False
    if status_code in (401, 403) or "invalid_api_key" in low or "unauthorized" in low or "无权使用模型" in message:
        return "auth", False
    if status_code == 413 or "payload too large" in low:
        return "payload", False
    if status_code in (400, 422) or "unknown parameter" in low or "invalid parameter" in low:
        return "payload", False
    if status_code in (408, 504, 524) or "timed out" in low or "timeout" in low:
        return "timeout", False
    if "content_filtered" in low or "image_safety" in low or "moderated" in low or "risk_control" in low:
        return "safety", False
    if status_code >= 500 or "无可用渠道" in message or "no available channel" in low:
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
    """Detect HTTP 200 HTML/WAF traps, Turnstile challenges, and 11 embedded JSON error envelopes."""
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
    is_html = (
        "text/html" in ctype
        or low_head.startswith("<!doctype")
        or low_head.startswith("<html")
        or "err_ngrok_6024" in low_head
        or "attention required" in low_head
        or "just a moment..." in low_head
        or cf_mitigated == "challenge"
    )
    if is_html:
        if "err_ngrok_6024" in low_head:
            msg = "检测到 Ngrok 免费版拦截页（ERR_NGROK_6024），请使用原生客户端并附带 ngrok-skip-browser-warning 请求头。"
        elif cf_mitigated == "challenge" or "just a moment" in low_head or "attention required" in low_head:
            msg = f"请求被 Cloudflare 防护页面拦截（HTTP {status_code}），请更换代理节点或检查中转站接入域名。"
        elif status_code == 524:
            msg = "网关等待上游响应超时（Cloudflare 524，超过约 100 秒），请核对中转站后台是否已扣费出图。"
        else:
            msg = f"接口返回了网页（HTML，HTTP {status_code}）而非模型数据，请检查 Base URL 是否漏写 /v1 或地址填错。"
        return {"category": "network", "message": msg, "retryable": False, "raw_code": status_code}

    # 3. Embedded JSON errors (HTTP 200 error syndrome)
    if isinstance(payload, dict):
        if payload.get("error"):
            msg = _extract_nested_error_msg(payload) or "云端接口返回错误"
            cat, ret = _classify_error_category(status_code, msg)
            return {"category": cat, "message": msg, "retryable": ret, "raw_code": status_code}
        if isinstance(payload.get("errors"), list) and payload["errors"]:
            msg = _extract_nested_error_msg(payload) or "云端接口返回错误列表"
            cat, ret = _classify_error_category(status_code, msg)
            return {"category": cat, "message": msg, "retryable": ret, "raw_code": status_code}
        if payload.get("success") is False:
            msg = _extract_nested_error_msg(payload) or "接口返回 success=false"
            cat, ret = _classify_error_category(status_code, msg)
            return {"category": cat, "message": msg, "retryable": ret, "raw_code": payload.get("code", status_code)}
        if str(payload.get("status") or "").strip().lower() == "error":
            msg = _extract_nested_error_msg(payload) or "接口返回 status=error"
            cat, ret = _classify_error_category(status_code, msg)
            return {"category": cat, "message": msg, "retryable": ret, "raw_code": "error"}
        if payload.get("is_image_safe") is False:
            return {"category": "safety", "message": "生成图片未通过安全审查（is_image_safe=false）。", "retryable": False, "raw_code": "SAFETY"}

        base_resp = payload.get("base_resp")
        if isinstance(base_resp, dict) and base_resp.get("status_code") is not None:
            try:
                bcode = int(base_resp["status_code"])
            except (TypeError, ValueError):
                bcode = -1
            if bcode != 0:
                msg = str(base_resp.get("status_msg") or f"MiniMax 错误码 {bcode}")
                cat, ret = _classify_error_category(status_code if status_code >= 400 else 400, msg)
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
            # Negative numeric codes (e.g. GPTGod -38/-39) are always errors
            is_neg_num = False
            try:
                num_code = int(code_val)
                is_neg_num = num_code < 0
            except (TypeError, ValueError):
                num_code = None

            if dialect_low in ("volc_cv", "jimeng_cv"):
                if num_code != 10000:
                    msg = _extract_nested_error_msg(payload) or f"火山视觉错误码 {code_val}"
                    return {"category": "relay", "message": msg, "retryable": False, "raw_code": code_val}
            elif is_neg_num:
                msg = _extract_nested_error_msg(payload) or f"中转站返回负错误码 {code_val}"
                cat, ret = _classify_error_category(status_code, msg)
                return {"category": cat, "message": msg, "retryable": ret, "raw_code": code_val}
            elif code_str not in ("0", "1", "200", "10000", "ok", "success", "succeeded", ""):
                # Midjourney submission codes 21/23/24 are errors; 22 is queued
                if dialect_low == "midjourney" and code_str == "22":
                    return None
                if not has_valid_result or code_str in ("400", "401", "402", "403", "404", "410", "429", "500", "502", "503", "504", "21", "23", "24"):
                    msg = _extract_nested_error_msg(payload) or f"业务错误码 {code_val}"
                    cat, ret = _classify_error_category(num_code or status_code, msg)
                    return {"category": cat, "message": msg, "retryable": ret, "raw_code": code_val}

        # Check Chinese relay error keywords inside message when no real output exists
        msg_hint = _extract_nested_error_msg(payload)
        if msg_hint and not payload.get("data") and not payload.get("output") and not payload.get("task_id"):
            for marker in _CN_ERROR_MARKERS:
                if marker in msg_hint:
                    cat, ret = _classify_error_category(status_code, msg_hint)
                    return {"category": cat, "message": msg_hint, "retryable": ret, "raw_code": status_code}

    # 4. Non-2xx status fallback
    if status_code >= 400:
        msg = _extract_nested_error_msg(payload) or head_text.strip()[:240] or f"HTTP {status_code}"
        cat, ret = _classify_error_category(status_code, msg)
        return {"category": cat, "message": msg, "retryable": ret, "raw_code": status_code}

    return None


@dataclass
class HttpAttemptResult:
    response: requests.Response
    trace_ids: dict[str, str] = field(default_factory=dict)
    attempts: int = 1
    used_proxy: bool = False
    pinned_ip: str = ""
    warnings: list[str] = field(default_factory=list)


def _translate_request_exception(exc: Exception, url: str) -> str:
    msg = str(exc)
    low = msg.lower()
    if isinstance(exc, requests.exceptions.InvalidSchema) and "socks" in low:
        return "当前环境缺少 SOCKS 代理支持组件（PySocks），请安装 PySocks 或将代理改为 HTTP 端口（如 http://127.0.0.1:7890）。"
    if "certificate_verify_failed" in low or isinstance(exc, requests.exceptions.SSLError):
        return f"安全证书校验失败（SSL/TLS），若位于企业网络或代理下，请确认已信任系统根证书：{msg[:180]}"
    if isinstance(exc, requests.exceptions.ProxyError):
        return f"无法连接本机或系统代理服务器，请检查代理软件是否已启动：{msg[:180]}"
    if isinstance(exc, requests.exceptions.Timeout):
        return f"请求超时（{url}），请检查网络或中转站负载。"
    return f"网络连接失败：{msg[:220]}"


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
    **kwargs: Any,
):
    """Send a single-hop streaming request, honoring proxy-first order & thread-pooled sessions."""
    inject_system_truststore()
    kwargs["allow_redirects"] = False
    merged_hdrs = dict(headers) if headers else {}
    merged_hdrs.setdefault("User-Agent", DEFAULT_USER_AGENT)
    merged_hdrs = apply_tunnel_headers(url, merged_hdrs)

    use_proxy, safe_cands, block_reason = resolve_request_targets(
        url,
        allow_loopback=allow_loopback,
        allow_private_lan=allow_private_lan,
    )
    if not safe_cands:
        raise RuntimeError(block_reason or "接口地址未通过安全校验（已拦截非法或内网地址）。")

    if use_proxy:
        proxies = resolve_proxy_config(url)
        sess = _get_thread_session(key="proxy", trust_env=False)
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
    **kwargs: Any,
) -> HttpAttemptResult:
    """Execute an HTTP request enforcing anti-double-charge policy, multi-IP failover & cancellation.

    - Write/billing POST requests default to `max_retries=0` (NEVER retried after send on ReadTimeout/5xx).
      Only pre-connect IP failover (ConnectTimeout / TCP refusal) and explicit HTTP 429 are retried.
    - Idempotent GET requests retry transient network errors, `RETRYABLE_GET_STATUSES`, and brief early 404s.
    - 3xx redirects are never auto-followed.
    """
    inject_system_truststore()
    method_up = method.upper()
    is_get_like = method_up in ("GET", "HEAD")
    eff_retries = (4 if is_get_like else 0) if max_retries is None else max(0, int(max_retries))

    merged_hdrs = dict(headers) if headers else {}
    merged_hdrs.setdefault("User-Agent", DEFAULT_USER_AGENT)
    merged_hdrs = apply_tunnel_headers(url, merged_hdrs)
    use_proxy, candidates, block_reason = resolve_request_targets(
        url,
        allow_loopback=allow_loopback,
        allow_private_lan=allow_private_lan,
    )
    proxies = resolve_proxy_config(url) if use_proxy else {}
    if not candidates:
        raise RuntimeError(block_reason or "云端接口地址未通过安全校验（已拦截非法或内网地址）。")

    if isinstance(timeout, (int, float)):
        eff_timeout: tuple[float, float] = (min(12.0, float(timeout)), float(timeout))
    else:
        eff_timeout = (float(timeout[0]), float(timeout[1]))

    # Track file object positions if retrying a safe pre-connect / 429 multipart upload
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

    attempts = 0
    ip_idx = 0
    grace_404_count = 0
    t_origin = started_at if started_at is not None else time.time()
    last_exc: Exception | None = None
    max_429_for_post = 2
    post_429_used = 0

    while True:
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("已取消云端请求")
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
                        timeout=eff_timeout,
                        allow_redirects=False,
                        cancel_event=cancel_event,
                        trust_env=False,
                        **kwargs,
                    )
                else:
                    if use_proxy:
                        sess = _get_thread_session(key="proxy", trust_env=False)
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
                        timeout=eff_timeout,
                        allow_redirects=False,
                        **kwargs,
                    )
                scope.attach_response(resp)
        except requests.exceptions.ConnectTimeout as exc:
            # Request body was NEVER transmitted -> safe to try next candidate IP (even for POST)
            last_exc = exc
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
            last_exc = exc
            # CRITICAL: NEVER auto-retry POST on ReadTimeout to avoid duplicate billing!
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
            last_exc = exc
            reset_thread_session("proxy" if use_proxy else f"direct:{'https' if url.lower().startswith('https') else 'http'}:{urllib.parse.urlsplit(url).hostname or ''}:{pinned_ip}")
            # Safe IP failover only when connection failed before sending (ConnectionRefused / NewConnectionError)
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
        # Retry explicit 429 (not yet billed) respecting Retry-After
        if code == 429:
            retry_after = parse_retry_after(resp.headers.get("Retry-After"))
            if is_get_like and attempts <= eff_retries:
                delay = retry_after if retry_after is not None else _RETRY_BACKOFF_SCHEDULE[min(attempts - 1, len(_RETRY_BACKOFF_SCHEDULE) - 1)]
                delay = min(15.0, delay + random.uniform(0.0, 0.3))
                if deadline is None or time.time() + delay < deadline:
                    resp.close()
                    _sleep_cancel(delay)
                    continue
            elif (not is_get_like) and post_429_used < max_429_for_post and eff_retries > 0:
                post_429_used += 1
                delay = retry_after if retry_after is not None else _RETRY_BACKOFF_SCHEDULE[post_429_used - 1]
                delay = min(10.0, delay + random.uniform(0.0, 0.3))
                if deadline is None or time.time() + delay < deadline:
                    resp.close()
                    _rewind_files()
                    _sleep_cancel(delay)
                    continue

        # Retry transient GET statuses (500/502/503/504/520-524/408)
        if is_get_like and code in RETRYABLE_GET_STATUSES and attempts <= eff_retries:
            delay = _RETRY_BACKOFF_SCHEDULE[min(attempts - 1, len(_RETRY_BACKOFF_SCHEDULE) - 1)]
            delay += random.uniform(0.0, 0.25)
            if deadline is None or time.time() + delay < deadline:
                resp.close()
                _sleep_cancel(delay)
                continue

        # Brief early 404 grace window for eventual-consistency polling endpoints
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
                resp.close()
                _sleep_cancel(delay)
                continue

        # Collect trace IDs using safe decoded body (supports br/zstd/gzip)
        parsed_body: Any = None
        try:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "json" in ctype:
                raw_dec = decode_response_content(resp)
                parsed_body = json.loads(raw_dec.decode("utf-8", errors="replace")) if raw_dec else None
        except Exception:
            parsed_body = None
        traces = extract_trace_ids(resp.headers, parsed_body)
        return HttpAttemptResult(
            response=resp,
            trace_ids=traces,
            attempts=attempts,
            used_proxy=use_proxy,
            pinned_ip=pinned_ip,
        )


def append_cloud_audit_record(
    data_dir: Path | None,
    record: dict[str, Any],
    *,
    extra_secrets: tuple[str, ...] = (),
) -> None:
    """Append a redacted JSONL audit entry for billing dispute / refund traceability."""
    if data_dir is None:
        return
    try:
        logs_dir = Path(data_dir) / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        audit_path = logs_dir / "cloud_audit.jsonl"
        payload = dict(record)
        payload.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        raw = json.dumps(payload, ensure_ascii=False)
        redacted = redact_text(raw, extra_secrets=extra_secrets)
        with open(audit_path, "a", encoding="utf-8") as fh:
            fh.write(redacted + "\n")
    except OSError:
        pass
