"""Structured rotating file logging with secret redaction for Naiwa Studio."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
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


def expand_secret_variants(value: str | None, *, include_short_keywords: bool = False) -> set[str]:
    """Expand composite keys (comma pools, Kling AK|SK / AK:SK, URL & JSON-escaped forms) into redactable variants."""
    variants: set[str] = set()
    if not value:
        return variants
    clean = str(value).strip()
    if len(clean) < 4:
        return variants

    _add_secret_encodings(variants, clean, include_short_keywords=include_short_keywords)
    for sep in (",", "|", ":"):
        if sep in clean:
            for part in clean.split(sep):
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
    variants = [home]
    home_slash = home.replace("\\", "/")
    if home_slash not in variants:
        variants.append(home_slash)
    home_esc = home.replace("\\", "\\\\")
    if home_esc not in variants:
        variants.append(home_esc)
    out = text
    if os.name == "nt":
        for v in variants:
            out = re.compile(re.escape(v), re.IGNORECASE).sub("~", out)
    else:
        for v in variants:
            out = out.replace(v, "~")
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
