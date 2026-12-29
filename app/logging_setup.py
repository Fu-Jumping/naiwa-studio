"""Structured rotating file logging with secret redaction for Naiwa Studio."""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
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
    "x-auth-token",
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
_ESCAPED_JSON_APIKEY_RE = re.compile(
    rf'(\\"(?:{_JSON_KEY_ALT})\\"[ \t]*:[ \t]*\\")((?:(?!\\").)+)(\\")',
    re.IGNORECASE,
)
_JSON_APIKEY_RE = re.compile(
    rf'("(?:{_JSON_KEY_ALT})"[ \t]*:[ \t]*")((?:\\.|[^"\\])+)(")',
    re.IGNORECASE,
)
_PYDICT_APIKEY_RE = re.compile(
    rf"('(?:{_JSON_KEY_ALT})'[ \t]*:[ \t]*')((?:\\.|[^'\\])+)(')",
    re.IGNORECASE,
)
_AUTH_SCHEME_HDR_RE = re.compile(
    rf"({_HDR_LEFT_BOUNDARY}(?:Proxy-)?Authorization[ \t]*[:=][ \t]*[\"']?(?:Bearer|Key|Basic|Token|APPCODE)[ \t]+)((?:(?!\\[nrt\"]|[\s,;}}\"']).)+)",
    re.IGNORECASE,
)
_AUTH_DIGEST_HDR_RE = re.compile(
    rf"({_HDR_LEFT_BOUNDARY}(?:Proxy-)?Authorization[ \t]*[:=][ \t]*[\"']?Digest[ \t]+)((?:(?!\\[nr]|[\r\n}}]|(?<!\\)\"[ \t]*(?:,[ \t]*\"|}}|$)).)+)",
    re.IGNORECASE,
)
_BARE_BEARER_RE = re.compile(
    rf"({_HDR_LEFT_BOUNDARY}(?:Bearer|APPCODE)[ \t]+)(?!(?:Bearer|Key|Basic|Digest|Token|APPCODE)\b)((?:(?!\\[nrt\"]|[\s,;}}\"']).)+)",
    re.IGNORECASE,
)
_AUTH_RAW_HDR_RE = re.compile(
    rf"({_HDR_LEFT_BOUNDARY}(?:Proxy-)?Authorization[ \t]*[:=][ \t]*[\"']?)(?!(?:Bearer|Key|Basic|Digest|Token|APPCODE)\b)((?:(?!\\[nrt\"]|[\s,;}}\"']).)+)",
    re.IGNORECASE,
)
_COOKIE_HDR_RE = re.compile(
    rf"({_HDR_LEFT_BOUNDARY}(?:Set-)?Cookie[ \t]*[:=][ \t]*)((?:(?!\\[nr]|[\r\n}}]|(?<!\\)\"[ \t]*(?:,[ \t]*\"|}}|$)).)+)",
    re.IGNORECASE,
)
_AUTH_HDR_KV_RE = re.compile(
    rf"({_HDR_LEFT_BOUNDARY}(?:{_KV_HDR_ALT})[ \t]*[:=][ \t]*[\"']?)((?:(?!\\[nrt\"]|[\"' \t\r\n,;}}\]&]).)+)",
    re.IGNORECASE,
)
_PROXY_URL_CREDS_RE = re.compile(r"((?:https?|socks(?:4a?|5h?)?)://)([^:@/\s]+):([^@/\s]+)@", re.IGNORECASE)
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


def _add_secret_encodings(variants: set[str], value: str) -> None:
    if len(value) < 4:
        return
    low = value.lower()
    if len(value) <= 6 and any(low in name for name in _HEADER_AND_JSON_KEY_NAMES_LOWER):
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


def expand_secret_variants(value: str | None) -> set[str]:
    """Expand composite keys (comma pools, Kling AK|SK / AK:SK, URL & JSON-escaped forms) into redactable variants."""
    variants: set[str] = set()
    if not value:
        return variants
    clean = str(value).strip()
    if len(clean) < 4:
        return variants

    _add_secret_encodings(variants, clean)
    for sep in (",", "|", ":"):
        if sep in clean:
            for part in clean.split(sep):
                p = part.strip()
                if len(p) >= 4:
                    _add_secret_encodings(variants, p)
    return variants


def register_secret_variants(value: str | None) -> None:
    """Register a secret plus its split pool / AK|SK / URL-encoded variants for redaction."""
    vars_set = expand_secret_variants(value)
    if not vars_set:
        return
    with _LOCK:
        _SECRETS.update(vars_set)


def register_secret(value: str | None) -> None:
    """Register a sensitive string (and composite variants) so it is always masked as `***`."""
    register_secret_variants(value)


def redact_text(text: str, extra_secrets: tuple[str, ...] | list[str] | set[str] | None = None) -> str:
    """Mask registered & ephemeral secrets (with split variants), token patterns, proxy creds, JWT & headers."""
    if not text:
        return text
    out = str(text)
    with _LOCK:
        combined = set(_SECRETS)
    if extra_secrets:
        for es in extra_secrets:
            combined.update(expand_secret_variants(es))
    # Redact structured tokens, headers, JSON fields and query params first so short registered secrets
    # can never corrupt a header/key name (e.g. "fal-k" mangling "x-fal-key" into "x-***ey").
    out = _PROXY_URL_CREDS_RE.sub(r"\1***:***@", out)
    out = _JWT_RE.sub("***", out)
    out = _SK_RE.sub("***", out)
    out = _ESCAPED_JSON_APIKEY_RE.sub(r"\1***\3", out)
    out = _JSON_APIKEY_RE.sub(r"\1***\3", out)
    out = _PYDICT_APIKEY_RE.sub(r"\1***\3", out)
    out = _QUERY_KEY_RE.sub(r"\1***", out)
    out = _PROXY_PATH_KEY_RE.sub(r"\1***", out)
    out = _AUTH_SCHEME_HDR_RE.sub(r"\1***", out)
    out = _AUTH_DIGEST_HDR_RE.sub(r"\1***", out)
    out = _BARE_BEARER_RE.sub(r"\1***", out)
    out = _AUTH_RAW_HDR_RE.sub(r"\1***", out)
    out = _COOKIE_HDR_RE.sub(r"\1***", out)
    out = _AUTH_HDR_KV_RE.sub(r"\1***", out)
    for sec in sorted(combined, key=len, reverse=True):
        if sec in out:
            out = out.replace(sec, "***")
    return out


def scrub_home_dir(text: str) -> str:
    """Replace the local user's home directory path with `~` for safe diagnostics sharing."""
    if not text:
        return text
    home = str(Path.home())
    if not home:
        return text
    out = text.replace(home, "~")
    home_slash = home.replace("\\", "/")
    if home_slash != home:
        out = out.replace(home_slash, "~")
    home_esc = home.replace("\\", "\\\\")
    if home_esc != home:
        out = out.replace(home_esc, "~")
    return out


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

        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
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
