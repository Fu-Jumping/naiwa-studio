"""Structured rotating file logging with secret redaction for Naiwa Studio."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.parse
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

LOGGER_NAME = "naiwa"
LOG_MAX_BYTES = 1_000_000
LOG_BACKUP_COUNT = 3
LOG_FORMAT = "%(asctime)s %(levelname)s [%(threadName)s] %(name)s: %(message)s"

_SENSITIVE_HEADER_KEYS: tuple[str, ...] = (
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "x-goog-api-key",
    "api-key",
    "apikey",
    "xi-api-key",
    "x-fal-key",
    "auth-token",
    "x-auth-token",
    "session-token",
    "x-session-token",
    "x-access-token",
    "x-dashscope-api-key",
    "x-key",
    "x-token",
    "x-secret",
    "x-api-secret",
    "x-secret-key",
    "private-token",
    "mj-api-secret",
    "cf-access-client-secret",
    "cf-access-client-id",
    "x-cashu",
    "cookie",
    "set-cookie",
)
_KV_HEADER_KEYS: tuple[str, ...] = tuple(
    sorted(
        (k for k in _SENSITIVE_HEADER_KEYS if k not in ("authorization", "proxy-authorization", "cookie", "set-cookie")),
        key=len,
        reverse=True,
    )
)
_JSON_SENSITIVE_KEYS: tuple[str, ...] = tuple(
    sorted(
        set(_SENSITIVE_HEADER_KEYS)
        | {
            "apiKey",
            "api_key",
            "secretKey",
            "secret_key",
            "access_token",
            "accessToken",
            "client_secret",
            "clientSecret",
            "refresh_token",
            "refreshToken",
            "id_token",
            "token",
            "secret",
            "password",
            "passwd",
        },
        key=len,
        reverse=True,
    )
)
_QUERY_SENSITIVE_KEYS: tuple[str, ...] = tuple(
    sorted(
        (
            "key",
            "api_key",
            "apikey",
            "api-key",
            "token",
            "access_token",
            "signature",
            "x-amz-signature",
            "x-amz-credential",
            "x-amz-security-token",
            "x-oss-signature",
            "ossaccesskeyid",
            "x-tos-signature",
            "x-goog-signature",
            "x-goog-credential",
            "sig",
            "auth",
            "secret",
            "client_secret",
        ),
        key=len,
        reverse=True,
    )
)

_HDR_LEFT_BOUNDARY = r"(?:(?<![A-Za-z0-9_-])|(?<=\\n)|(?<=\\r)|(?<=\\t))"
_KV_HDR_ALT = "|".join(re.escape(k) for k in _KV_HEADER_KEYS)
_JSON_KEY_ALT = "|".join(re.escape(k) for k in _JSON_SENSITIVE_KEYS)
_QUERY_KEY_ALT = "|".join(re.escape(k) for k in _QUERY_SENSITIVE_KEYS)

_SK_RE = re.compile(r"\b(?:sk-[A-Za-z0-9_\-]{8,}|AIza[A-Za-z0-9_\-]{20,}|FK-[A-Za-z0-9_\-]{6,}|r8_[A-Za-z0-9]{8,})\b")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\b")
_QTOK = r'(?:\\+["\']|["\'])'
_AUTH_SINGLE_SCHEMES = r"Bearer|Key|Basic|Token|APPCODE"
_AUTH_MULTI_SCHEMES = r"Digest|AWS4-HMAC-SHA256|Hawk|MAC|Signature|OAuth|HMAC|ApiKey|Negotiate|NTLM"
_AUTH_ALL_SCHEMES = rf"{_AUTH_SINGLE_SCHEMES}|{_AUTH_MULTI_SCHEMES}"
_AUTH_HEADER_KEYS_LOWER: frozenset[str] = frozenset({"authorization", "proxy-authorization"})
_AUTH_ALL_SCHEMES_LOWER: frozenset[str] = frozenset(s.lower() for s in _AUTH_ALL_SCHEMES.split("|"))

_ESCAPED_JSON_APIKEY_PREFIX_RE = re.compile(
    rf'(\\"({_JSON_KEY_ALT})\\"[ \t]*:[ \t]*\\")',
    re.IGNORECASE,
)


def _scan_escaped_json_str_end(text: str, val_start: int) -> tuple[int, int, bool]:
    n = len(text)
    i = val_start
    while i < n:
        ch = text[i]
        if ch == "\\":
            bs_start = i
            while i < n and text[i] == "\\":
                i += 1
            bs_count = i - bs_start
            if i < n and text[i] == '"':
                rem = bs_count % 4
                if rem == 1:
                    if (i - 1) > val_start:
                        return i + 1, i + 1, False
                    return -1, i + 1, True
                if rem == 3:
                    i += 1
                    continue
                return -1, i + 1, True
            continue
        if ch == '"':
            return -1, i + 1, True
        i += 1
    return -1, i, False


def _redact_escaped_json_apikeys(text: str, mask: str = "***") -> str:
    """Deterministic O(N) redaction for double-escaped JSON sensitive fields (ReDoS-safe)."""
    if not text or '\\"' not in text:
        return text
    n = len(text)
    out: list[str] = []
    last_emit = 0
    search_pos = 0
    while search_pos < n:
        m = _ESCAPED_JSON_APIKEY_PREFIX_RE.search(text, search_pos)
        if m is None:
            break
        key_low = m.group(2).lower()
        val_start = m.end()
        found_end, next_i, outer_broken = _scan_escaped_json_str_end(text, val_start)
        if found_end != -1:
            raw_val = text[val_start : found_end - 2]
            out.append(text[last_emit:val_start])
            out.append(f'{mask}\\"')
            cur_end = found_end
            if key_low in _AUTH_HEADER_KEYS_LOWER and raw_val.strip().lower() in _AUTH_ALL_SCHEMES_LOWER:
                while cur_end < n:
                    ws_end = cur_end
                    while ws_end < n and text[ws_end] in " \t":
                        ws_end += 1
                    if ws_end == cur_end or ws_end + 1 >= n or text[ws_end] != "\\" or text[ws_end + 1] != '"':
                        break
                    adj_start = ws_end + 2
                    adj_end, _, _ = _scan_escaped_json_str_end(text, adj_start)
                    if adj_end == -1:
                        break
                    out.append(text[cur_end:adj_start])
                    out.append(f'{mask}\\"')
                    cur_end = adj_end
            last_emit = cur_end
            search_pos = cur_end
        elif outer_broken:
            search_pos = next_i
        else:
            break
    if last_emit == 0:
        return text
    out.append(text[last_emit:])
    return "".join(out)


class _EscapedJsonApikeyScanner:
    """Drop-in `.sub()` shim preserving `_ESCAPED_JSON_APIKEY_RE.sub(r'\\1***\\3', out)` in O(N) time."""

    @staticmethod
    def sub(repl: str, text: str) -> str:
        mask = "***"
        if isinstance(repl, str) and repl.startswith(r"\1") and repl.endswith(r"\3"):
            mask = repl[2:-2]
        return _redact_escaped_json_apikeys(text, mask=mask)


_ESCAPED_JSON_APIKEY_RE = _EscapedJsonApikeyScanner()

_JSON_KV_PREFIX_RE = re.compile(rf'"({_JSON_KEY_ALT})"[ \t]*:[ \t]*(["\'])', re.IGNORECASE)
_PYDICT_KV_PREFIX_RE = re.compile(rf"'({_JSON_KEY_ALT})'[ \t]*:[ \t]*([\"'])", re.IGNORECASE)


def _scan_quoted_str_end(text: str, val_start: int, quote_char: str) -> int:
    n = len(text)
    i = val_start
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == quote_char:
            return i
        i += 1
    return -1


def _redact_quoted_kv(text: str, prefix_re: re.Pattern[str], mask: str = "***") -> str:
    """Deterministic O(N) redaction for JSON/Python-dict quoted key-value pairs (including mixed quotes & split auth tokens)."""
    if not text:
        return text
    n = len(text)
    out: list[str] = []
    last_emit = 0
    search_pos = 0
    exhausted_vq: set[str] = set()
    while search_pos < n:
        m = prefix_re.search(text, search_pos)
        if m is None:
            break
        key_low = m.group(1).lower()
        vq = m.group(2)
        val_start = m.end()
        if vq in exhausted_vq:
            search_pos = val_start
            continue
        close_pos = _scan_quoted_str_end(text, val_start, vq)
        if close_pos == -1:
            exhausted_vq.add(vq)
            search_pos = val_start
            continue
        if close_pos == val_start:
            search_pos = close_pos + 1
            continue
        raw_val = text[val_start:close_pos]
        out.append(text[last_emit:val_start])
        out.append(mask)
        out.append(vq)
        cur_end = close_pos + 1
        if key_low in _AUTH_HEADER_KEYS_LOWER and raw_val.strip().lower() in _AUTH_ALL_SCHEMES_LOWER:
            while cur_end < n:
                ws_end = cur_end
                while ws_end < n and text[ws_end] in " \t":
                    ws_end += 1
                if ws_end == cur_end or ws_end >= n or text[ws_end] not in ('"', "'"):
                    break
                aq = text[ws_end]
                if aq in exhausted_vq:
                    break
                adj_start = ws_end + 1
                adj_close = _scan_quoted_str_end(text, adj_start, aq)
                if adj_close == -1:
                    exhausted_vq.add(aq)
                    break
                if adj_close == adj_start:
                    out.append(text[cur_end : adj_close + 1])
                else:
                    out.append(text[cur_end:adj_start])
                    out.append(mask)
                    out.append(aq)
                cur_end = adj_close + 1
        last_emit = cur_end
        search_pos = cur_end
    if last_emit == 0:
        return text
    out.append(text[last_emit:])
    return "".join(out)


class _QuotedKvScanner:
    """Drop-in `.sub()` shim preserving `_JSON_APIKEY_RE` / `_PYDICT_APIKEY_RE` `.sub(r'\\1***\\3', out)` in O(N) time."""

    def __init__(self, prefix_re: re.Pattern[str]) -> None:
        self._prefix_re = prefix_re

    def sub(self, repl: str, text: str) -> str:
        mask = "***"
        if isinstance(repl, str) and repl.startswith(r"\1") and repl.endswith(r"\3"):
            mask = repl[2:-2]
        return _redact_quoted_kv(text, self._prefix_re, mask=mask)


_JSON_APIKEY_RE = _QuotedKvScanner(_JSON_KV_PREFIX_RE)
_PYDICT_APIKEY_RE = _QuotedKvScanner(_PYDICT_KV_PREFIX_RE)


def _build_auth_value_pattern(unquoted_stop_chars: str, *, allow_open_q: bool = False) -> str:
    tail = rf'(?:\\+(?!["\'nrt\\])|[^{unquoted_stop_chars}\\])*'
    edq = rf'(?P<q_edq>\\+")(?:[^\\\r\n]|(?!\\(?=[nr])|(?P=q_edq))\\+(?!\\))+?(?P=q_edq){tail}'
    esq = rf"(?P<q_esq>\\+')(?:[^\\\r\n]|(?!\\(?=[nr])|(?P=q_esq))\\+(?!\\))+?(?P=q_esq){tail}"
    dq = rf'"(?P<v_dq>(?:\\[^nr\r\n]|[^"\\\r\n])+)"{tail}'
    sq = rf"'(?P<v_sq>(?:\\[^nr\r\n]|[^'\\\r\n])+)'{tail}"
    unq = rf'(?P<q_unq>{_QTOK}*)(?:\\+(?!["\'nrt\\])|[^{unquoted_stop_chars}\\])+'
    if allow_open_q:
        in_open_pq = r'(?(open_pq)(?:\\[^nr\r\n]|(?!(?P=open_pq))[^\\\r\n])+(?=(?P=open_pq))|(?!))'
        in_open_eq = r'(?(open_eq)(?:[^\\\r\n]|(?!\\(?=[nr])|(?P=open_eq))\\+(?!\\))+?(?=(?P=open_eq))|(?!))'
        return rf"(?:{edq}|{esq}|{dq}|{sq}|{in_open_pq}|{in_open_eq}|{unq})"
    return rf"(?:{edq}|{esq}|{dq}|{sq}|{unq})"


def _mask_auth_match(m: re.Match[str]) -> str:
    gd = m.groupdict()
    prefix = gd["prefix"]
    if gd.get("q_edq"):
        q = gd["q_edq"]
        return f"{prefix}{q}***{q}"
    if gd.get("q_esq"):
        q = gd["q_esq"]
        return f"{prefix}{q}***{q}"
    if gd.get("v_dq") is not None:
        return f'{prefix}"***"'
    if gd.get("v_sq") is not None:
        return f"{prefix}'***'"
    q_unq = gd.get("q_unq") or ""
    return f"{prefix}{q_unq}***"


_AUTH_SCHEME_HDR_RE = re.compile(
    rf"(?P<prefix>{_HDR_LEFT_BOUNDARY}(?:Proxy-)?Authorization[ \t]*[:=][ \t]*"
    rf"(?:{_QTOK}+(?:{_AUTH_SINGLE_SCHEMES}){_QTOK}+"
    rf"|(?:{_QTOK}*(?:(?P<open_eq>\\+[\"'])|(?P<open_pq>[\"'])))?(?:{_AUTH_SINGLE_SCHEMES}))[ \t]+)"
    rf"{_build_auth_value_pattern(r'\s,;}\"\'', allow_open_q=True)}",
    re.IGNORECASE,
)

_AUTH_MULTI_PREFIX_RE = re.compile(
    rf"(?P<prefix>{_HDR_LEFT_BOUNDARY}(?:Proxy-)?Authorization[ \t]*[:=][ \t]*"
    rf"(?:{_QTOK}+(?:{_AUTH_MULTI_SCHEMES}){_QTOK}+"
    rf"|(?:{_QTOK}*(?P<open_q>{_QTOK}))?(?:{_AUTH_MULTI_SCHEMES}))[ \t]+)",
    re.IGNORECASE,
)
_COOKIE_PREFIX_RE = re.compile(
    rf"(?P<prefix>{_HDR_LEFT_BOUNDARY}(?:Set-)?Cookie[ \t]*[:=][ \t]*)",
    re.IGNORECASE,
)
_EMPTY_QUOTED_TOKENS = frozenset({'""', "''", r'\"\"', r"\'\'"})


def _is_outer_quote_boundary(text: str, pos: int, quote_tok: str) -> bool:
    """Return True if `pos` (right after an unmatched quote token) sits at a JSON/dict/EOL boundary."""
    n = len(text)
    j = pos
    while j < n and text[j] in " \t":
        j += 1
    if j >= n or text[j] in ("}", "\r", "\n"):
        return True
    if text[j] == ",":
        j += 1
        while j < n and text[j] in " \t":
            j += 1
        if j < n:
            if quote_tok == '\\"':
                return j + 1 < n and text[j] == "\\" and text[j + 1] == '"'
            return text[j] in ('"', "'")
    return False


def _scan_header_value_end(text: str, val_start: int, open_q: str | None = None) -> int:
    """Linear-time O(N) quote- and brace-aware scanner for multi-param Auth and Cookie header values."""
    n = len(text)
    if open_q:
        if open_q in ('"', "'"):
            i = val_start
            while i < n:
                ch = text[i]
                if ch in ("\r", "\n"):
                    break
                if ch == "\\":
                    if i + 1 < n and text[i + 1] in ("n", "r"):
                        break
                    i += 2 if i + 1 < n else 1
                    continue
                if ch == open_q:
                    break
                i += 1
            return i
        i = val_start
        while i < n:
            ch = text[i]
            if ch in ("\r", "\n"):
                break
            if ch == "\\":
                bs_start = i
                while i < n and text[i] == "\\":
                    i += 1
                bs_count = i - bs_start
                if i < n and text[i] in ("n", "r") and bs_count == 1:
                    return bs_start
                if i < n and text[bs_start : i + 1] == open_q:
                    return bs_start
                if i < n and text[i] in ('"', "'"):
                    i += 1
                continue
            if ch in ('"', "'") and _is_outer_quote_boundary(text, i + 1, ch):
                break
            i += 1
        return i

    i = val_start
    in_quote: str | None = None
    brace_depth = 0
    while i < n:
        ch = text[i]
        if ch in ("\r", "\n"):
            break
        if in_quote is not None:
            if in_quote in ('"', "'"):
                if ch == "\\":
                    if i + 1 < n and text[i + 1] in ("n", "r"):
                        break
                    i += 2 if i + 1 < n else 1
                    continue
                if ch == in_quote:
                    in_quote = None
                    i += 1
                    continue
                if in_quote == "'" and ch == '"' and _is_outer_quote_boundary(text, i + 1, ch):
                    break
                i += 1
                continue
            if ch == "\\":
                bs_start = i
                while i < n and text[i] == "\\":
                    i += 1
                bs_count = i - bs_start
                if i < n and text[i] in ("n", "r") and bs_count == 1:
                    return bs_start
                if i < n and bs_count % 2 == 1 and f"\\{text[i]}" == in_quote:
                    if bs_count == 1:
                        in_quote = None
                    i += 1
                    continue
                continue
            if ch in ('"', "'") and _is_outer_quote_boundary(text, i + 1, ch):
                break
            i += 1
            continue
        if ch == "\\":
            bs_start = i
            while i < n and text[i] == "\\":
                i += 1
            bs_count = i - bs_start
            if i < n and text[i] in ("n", "r") and bs_count == 1:
                return bs_start
            if i < n and text[i] in ('"', "'") and bs_count == 1:
                qtok = f"\\{text[i]}"
                if _is_outer_quote_boundary(text, i + 1, qtok):
                    return bs_start
                in_quote = qtok
                i += 1
                continue
            if i < n and text[i] in ('"', "'") and bs_count % 2 == 1:
                in_quote = f"\\{text[i]}"
                i += 1
                continue
            continue
        if ch in ('"', "'"):
            if _is_outer_quote_boundary(text, i + 1, ch):
                break
            in_quote = ch
            i += 1
            continue
        if ch == "{":
            brace_depth += 1
            i += 1
            continue
        if ch == "}":
            if brace_depth > 0:
                brace_depth -= 1
                i += 1
                continue
            break
        i += 1
    return i


def _redact_header_values(text: str, prefix_re: re.Pattern[str], mask: str = "***") -> str:
    """Deterministic O(N) quote- and brace-aware redaction for multi-param Auth and Cookie headers."""
    if not text:
        return text
    n = len(text)
    out: list[str] = []
    last_emit = 0
    search_pos = 0
    while search_pos < n:
        m = prefix_re.search(text, search_pos)
        if m is None:
            break
        val_start = m.end()
        open_q = m.groupdict().get("open_q")
        val_end = _scan_header_value_end(text, val_start, open_q=open_q)
        if val_end <= val_start:
            search_pos = max(val_start, search_pos + 1)
            continue
        raw_val = text[val_start:val_end]
        if raw_val in _EMPTY_QUOTED_TOKENS:
            search_pos = val_end
            continue
        out.append(text[last_emit:val_start])
        out.append(mask)
        last_emit = val_end
        search_pos = val_end
    if last_emit == 0:
        return text
    out.append(text[last_emit:])
    return "".join(out)


class _HeaderValueScanner:
    """Drop-in `.sub()` shim preserving `.sub(r'\\1***', out)` in O(N) time."""

    def __init__(self, prefix_re: re.Pattern[str]) -> None:
        self._prefix_re = prefix_re

    def sub(self, repl: str, text: str) -> str:
        mask = "***"
        if isinstance(repl, str) and repl.startswith(r"\1"):
            mask = repl[2:]
        return _redact_header_values(text, self._prefix_re, mask=mask)


_AUTH_DIGEST_HDR_RE = _HeaderValueScanner(_AUTH_MULTI_PREFIX_RE)
_STANDALONE_SCHEME_LOOKAHEAD = rf"(?!(?:{_QTOK}*(?:{_AUTH_ALL_SCHEMES}){_QTOK}*)(?=[ \t]+|$|[,;}}\r\n]))"
_BARE_BEARER_RE = re.compile(
    rf"(?P<prefix>{_HDR_LEFT_BOUNDARY}(?:Bearer|APPCODE)[ \t]+)"
    rf"{_STANDALONE_SCHEME_LOOKAHEAD}"
    rf"{_build_auth_value_pattern(r'\s,;}\"\'')}",
    re.IGNORECASE,
)
_AUTH_RAW_HDR_RE = re.compile(
    rf"(?P<prefix>{_HDR_LEFT_BOUNDARY}(?:Proxy-)?Authorization[ \t]*[:=][ \t]*)"
    rf"{_STANDALONE_SCHEME_LOOKAHEAD}"
    rf"{_build_auth_value_pattern(r'\s,;}\"\'')}",
    re.IGNORECASE,
)
_COOKIE_HDR_RE = _HeaderValueScanner(_COOKIE_PREFIX_RE)
_AUTH_HDR_KV_RE = re.compile(
    rf"(?P<prefix>{_HDR_LEFT_BOUNDARY}(?:{_KV_HDR_ALT})[ \t]*[:=][ \t]*)"
    rf"{_build_auth_value_pattern(r'\"\' \t\r\n,;}\]&')}",
    re.IGNORECASE,
)
_PROXY_URL_CREDS_RE = re.compile(r"((?:https?|socks(?:4a?|5h?)?)://)([^:@/\s]+):([^@/\s]+)@", re.IGNORECASE)
_PROXY_URL_USER_RE = re.compile(
    r"((?:https?|socks(?:4a?|5h?)?)://)([^:@/\s,;\"'<>()\[\]{}]+)@",
    re.IGNORECASE,
)
_QUERY_KEY_RE = re.compile(
    rf"((?:[?&]|%3[fF]|%26|\\u0026|\\u003[fF])(?:{_QUERY_KEY_ALT})(?:=|%3[dD]|\\u003[dD]))((?:(?!%26|\\u0026|\\[nrt\"]|&|\s|[\"'<>}}\])]).)+)",
    re.IGNORECASE,
)
_PROXY_PATH_KEY_RE = re.compile(r"(/proxy(?:-plus)?/)[^/?&\s\"']+", re.IGNORECASE)

_LOCK = threading.Lock()
_SECRETS: set[str] = set()
_ACTIVE_LOG_PATH: Path | None = None
_ACTIVE_HANDLER: RotatingFileHandler | None = None
_ORIG_EXCEPTHOOK: Any = None
_EXCEPTHOOK_INSTALLED = False


_HEADER_AND_JSON_KEY_NAMES_LOWER: frozenset[str] = frozenset(
    k.lower() for k in (*_KV_HEADER_KEYS, *_JSON_SENSITIVE_KEYS, *_QUERY_SENSITIVE_KEYS)
)


def _add_secret_encodings(variants: set[str], value: str, *, include_short_keywords: bool = False) -> None:
    if len(value) < 4:
        return
    low = value.lower()
    if (
        not include_short_keywords
        and len(value) <= 6
        and any(low in name for name in _HEADER_AND_JSON_KEY_NAMES_LOWER)
    ):
        return
    variants.add(value)
    quoted = urllib.parse.quote(value, safe="")
    variants.add(quoted)
    esc_ascii = json.dumps(value, ensure_ascii=True)[1:-1]
    esc_unicode = json.dumps(value, ensure_ascii=False)[1:-1]
    variants.add(esc_ascii)
    variants.add(esc_unicode)
    if quoted != value:
        variants.add(json.dumps(quoted, ensure_ascii=True)[1:-1])


_SECRET_POOL_SEPS = frozenset({",", "，", ";", "；", "\r", "\n"})
_SECRET_POOL_ESCAPABLE = frozenset({"\\", ",", "，", ";", "；"})
_SECRET_MULTI_SPLIT_RE = re.compile(r"[,，;；|\r\n:]+")
_SECRET_SUBKEY_SPLIT_RE = re.compile(r"[|:]+")


def _split_escaped_secret_pool(raw: str) -> list[str]:
    tokens: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n and raw[i + 1] in _SECRET_POOL_ESCAPABLE:
            buf.append(raw[i + 1])
            i += 2
            continue
        if ch in _SECRET_POOL_SEPS:
            if buf:
                tokens.append("".join(buf))
                buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if buf:
        tokens.append("".join(buf))
    return tokens


def expand_secret_variants(value: str | None, *, include_short_keywords: bool = False) -> set[str]:
    """Expand composite keys (multi-sep pools, escaped pool tokens, AK|SK / AK:SK, URL & JSON-escaped forms)."""
    variants: set[str] = set()
    if not value:
        return variants
    clean = str(value).strip()
    if len(clean) < 4:
        return variants

    _add_secret_encodings(variants, clean, include_short_keywords=include_short_keywords)

    for tok in _split_escaped_secret_pool(clean):
        p = tok.strip()
        if len(p) >= 4:
            _add_secret_encodings(variants, p, include_short_keywords=include_short_keywords)
        if "|" in p or ":" in p:
            for sub in _SECRET_SUBKEY_SPLIT_RE.split(p):
                sp = sub.strip()
                if len(sp) >= 4:
                    _add_secret_encodings(variants, sp, include_short_keywords=include_short_keywords)

    if _SECRET_MULTI_SPLIT_RE.search(clean):
        for part in _SECRET_MULTI_SPLIT_RE.split(clean):
            p = part.strip()
            if len(p) >= 4:
                _add_secret_encodings(variants, p, include_short_keywords=include_short_keywords)
    return variants


def register_secret_variants(value: str | None) -> None:
    """Register a secret plus its split pool / AK|SK / URL-encoded variants for redaction."""
    vars_set = expand_secret_variants(value, include_short_keywords=True)
    if not vars_set:
        return
    with _LOCK:
        _SECRETS.update(vars_set)


def register_secret(value: str | None) -> None:
    """Register a sensitive string (and composite variants) so it is always masked as `***`."""
    register_secret_variants(value)


def _is_key_name_substring(secret_val: str) -> bool:
    low = secret_val.lower()
    return any(low in name for name in _HEADER_AND_JSON_KEY_NAMES_LOWER)


def _mask_context_short_secret(text: str, secret_val: str) -> str:
    """Mask short/key-like secrets only in value contexts without mangling HTTP header or JSON key names."""
    esc = re.escape(secret_val)
    pat = re.compile(
        rf"(?<![A-Za-z0-9_-])(?P<val>{esc})(?![A-Za-z0-9_-])(?![ \t]*(?:[:=]|(?:\\[\"']|[\"'])[ \t]*:))"
    )
    return pat.sub("***", text)


def redact_text(text: str, extra_secrets: tuple[str, ...] | list[str] | set[str] | None = None) -> str:
    """Mask registered & ephemeral secrets (with split variants), token patterns, proxy creds, JWT & headers."""
    if not text:
        return text
    out = str(text)
    with _LOCK:
        combined = set(_SECRETS)
    if extra_secrets:
        for es in extra_secrets:
            combined.update(expand_secret_variants(es, include_short_keywords=True))

    pre_secrets: list[str] = []
    post_plain_secrets: list[str] = []
    post_ctx_secrets: list[str] = []
    for sec in combined:
        if _is_key_name_substring(sec):
            post_ctx_secrets.append(sec)
        elif len(sec) >= 8:
            pre_secrets.append(sec)
        else:
            post_plain_secrets.append(sec)

    # 1. Replace full registered/ephemeral secrets (len >= 8, non-key-name substrings) BEFORE structured regexes
    #    so delimiters like `.`, `/`, `&`, `;`, `)`, `]` cannot get truncated leaving trailing plaintext behind.
    for sec in sorted(pre_secrets, key=len, reverse=True):
        if sec in out:
            out = out.replace(sec, "***")

    # 2. Apply structured token, header, JSON field, query param and proxy-cred patterns.
    out = _PROXY_URL_CREDS_RE.sub(r"\1***:***@", out)
    out = _PROXY_URL_USER_RE.sub(r"\1***@", out)
    out = _JWT_RE.sub("***", out)
    out = _SK_RE.sub("***", out)
    out = _redact_escaped_json_apikeys(out)
    out = _JSON_APIKEY_RE.sub(r"\1***\3", out)
    out = _PYDICT_APIKEY_RE.sub(r"\1***\3", out)
    out = _QUERY_KEY_RE.sub(r"\1***", out)
    out = _PROXY_PATH_KEY_RE.sub(r"\1***", out)
    out = _AUTH_SCHEME_HDR_RE.sub(_mask_auth_match, out)
    out = _AUTH_DIGEST_HDR_RE.sub(r"\1***", out)
    out = _BARE_BEARER_RE.sub(_mask_auth_match, out)
    out = _AUTH_RAW_HDR_RE.sub(_mask_auth_match, out)
    out = _COOKIE_HDR_RE.sub(r"\1***", out)
    out = _AUTH_HDR_KV_RE.sub(_mask_auth_match, out)

    # 3. Replace remaining short secrets without corrupting HTTP header names or JSON key names.
    for sec in sorted(post_plain_secrets, key=len, reverse=True):
        if sec in out:
            out = out.replace(sec, "***")
    for sec in sorted(post_ctx_secrets, key=len, reverse=True):
        if sec in out:
            out = _mask_context_short_secret(out, sec)
    return out


def scrub_home_dir(text: str) -> str:
    """Replace the local user's home directory path with `~` for safe diagnostics sharing."""
    if not text:
        return text
    home = str(Path.home())
    if not home:
        return text
    home_trimmed = home.rstrip("\\/")
    if not home_trimmed or (len(home_trimmed) == 2 and home_trimmed[1] == ":"):
        return text
    variants: list[str] = []
    for candidate in (
        home_trimmed.replace("\\", "\\\\"),
        home_trimmed,
        home_trimmed.replace("\\", "/"),
    ):
        if candidate and candidate not in variants:
            variants.append(candidate)
    flags = re.IGNORECASE if os.name == "nt" else 0
    out = text
    for v in variants:
        pat = re.compile(re.escape(v) + r'(?=$|[\\/\r\n\t "\',;:=)\]}<>]|\.(?![A-Za-z0-9_-]))', flags)
        out = pat.sub("~", out)
    return out


def _replace_log_with_retry(src: str | Path, dst: str | Path, *, attempts: int = 5) -> None:
    last_err: OSError | None = None
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if not (isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32, 33)):
                raise
            last_err = exc
            time.sleep(0.02 * (attempt + 1))
    if last_err is not None:
        raise last_err


class _SafeRotatingFileHandler(RotatingFileHandler):
    """Windows-safe RotatingFileHandler using atomic `os.replace` with retry & lock backoff."""

    _ROLLOVER_BACKOFF_SEC = 30.0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._rollover_retry_after = 0.0

    def createLock(self) -> None:
        super().createLock()
        if not isinstance(self.lock, type(threading.RLock())):
            self.lock = threading.RLock()

    def _open(self) -> Any:
        Path(self.baseFilename).parent.mkdir(parents=True, exist_ok=True)
        return super()._open()

    def shouldRollover(self, record: logging.LogRecord) -> int:
        if self.backupCount <= 0:
            return 0
        if self._rollover_retry_after > 0.0 and time.monotonic() < self._rollover_retry_after:
            return 0
        try:
            return super().shouldRollover(record)
        except OSError:
            self._rollover_retry_after = time.monotonic() + self._ROLLOVER_BACKOFF_SEC
            return 0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if self.shouldRollover(record):
                self.doRollover()
            logging.FileHandler.emit(self, record)
        except OSError:
            self._rollover_retry_after = time.monotonic() + self._ROLLOVER_BACKOFF_SEC
            if self.stream is not None:
                try:
                    self.stream.close()
                except OSError:
                    pass
                self.stream = None
        except Exception:
            self.handleError(record)

    def doRollover(self) -> None:
        self.acquire()
        try:
            if self.stream:
                self.stream.close()
                self.stream = None
            try:
                if self.backupCount > 0:
                    for i in range(self.backupCount - 1, 0, -1):
                        sfn = self.rotation_filename(f"{self.baseFilename}.{i}")
                        dfn = self.rotation_filename(f"{self.baseFilename}.{i + 1}")
                        if os.path.exists(sfn):
                            _replace_log_with_retry(sfn, dfn)
                    dfn = self.rotation_filename(f"{self.baseFilename}.1")
                    if os.path.exists(self.baseFilename):
                        _replace_log_with_retry(self.baseFilename, dfn)
                self._rollover_retry_after = 0.0
            except OSError:
                # File is temporarily held open on Windows (e.g. diagnostics export or antivirus);
                # defer rollover and continue appending rather than crashing or dropping logs.
                self._rollover_retry_after = time.monotonic() + self._ROLLOVER_BACKOFF_SEC
            if not self.delay:
                try:
                    self.stream = self._open()
                except OSError:
                    self._rollover_retry_after = time.monotonic() + self._ROLLOVER_BACKOFF_SEC
        finally:
            self.release()


class _RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            redacted = redact_text(msg)
            if redacted != msg:
                record.msg = redacted
                record.args = None
        except Exception:
            pass
        return True


class _RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact_text(super().format(record))


def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
    try:
        import traceback

        tname = args.thread.name if args.thread is not None else "unknown"
        tb_txt = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
        logging.getLogger("naiwa.thread").error(
            "Uncaught exception in thread %s: %s",
            tname,
            redact_text(tb_txt),
        )
    except Exception:
        pass


def _install_excepthook() -> None:
    global _ORIG_EXCEPTHOOK, _EXCEPTHOOK_INSTALLED
    if _EXCEPTHOOK_INSTALLED:
        return
    _ORIG_EXCEPTHOOK = threading.excepthook
    threading.excepthook = _thread_excepthook
    _EXCEPTHOOK_INSTALLED = True


def setup_logging(data_dir: Path) -> Path:
    """Configure idempotent rotating file logging under `<data_dir>/logs/naiwa.log`."""
    global _ACTIVE_LOG_PATH, _ACTIVE_HANDLER
    log_path = (Path(data_dir).resolve() / "logs" / "naiwa.log").resolve()
    with _LOCK:
        logger = logging.getLogger(LOGGER_NAME)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        _install_excepthook()

        if _ACTIVE_LOG_PATH == log_path and _ACTIVE_HANDLER is not None and _ACTIVE_HANDLER in logger.handlers:
            return log_path

        # Close and detach any previous file handler before attaching the new path
        if _ACTIVE_HANDLER is not None:
            try:
                logger.removeHandler(_ACTIVE_HANDLER)
            except Exception:
                pass
            try:
                _ACTIVE_HANDLER.close()
            except Exception:
                pass
            _ACTIVE_HANDLER = None
            _ACTIVE_LOG_PATH = None

        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        handler = _SafeRotatingFileHandler(
            str(log_path),
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
            delay=True,
        )
        handler.setLevel(logging.INFO)
        handler.addFilter(_RedactFilter())
        handler.setFormatter(_RedactingFormatter(LOG_FORMAT))
        logger.addHandler(handler)
        _ACTIVE_HANDLER = handler
        _ACTIVE_LOG_PATH = log_path
        return log_path


def shutdown_logging() -> None:
    """Flush, close, and detach the active rotating log file handler."""
    global _ACTIVE_LOG_PATH, _ACTIVE_HANDLER
    with _LOCK:
        logger = logging.getLogger(LOGGER_NAME)
        if _ACTIVE_HANDLER is not None:
            try:
                logger.removeHandler(_ACTIVE_HANDLER)
            except Exception:
                pass
            try:
                _ACTIVE_HANDLER.flush()
            except Exception:
                pass
            try:
                _ACTIVE_HANDLER.close()
            except Exception:
                pass
            _ACTIVE_HANDLER = None
        _ACTIVE_LOG_PATH = None


def get_active_log_path() -> Path | None:
    with _LOCK:
        return _ACTIVE_LOG_PATH
