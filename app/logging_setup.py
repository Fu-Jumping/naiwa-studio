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

from app.fs_utils import get_windows_short_path, replace_file_with_retry
from app.runtime_paths import safe_home_dir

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
_FALLBACK_HANDLER: logging.Handler | None = None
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


_HOME_LEFT_BLOCK_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
_HOME_RIGHT_BOUNDARY_CHARS = frozenset("\\/ \t\r\n\"'`<>|,;)]}:?&")


def _scrub_home_variant(text: str, variant: str, *, case_insensitive: bool) -> str:
    if not case_insensitive and variant not in text:
        return text
    pat = re.compile(re.escape(variant), re.IGNORECASE if case_insensitive else 0)
    if pat.search(text) is None:
        return text
    n = len(text)

    def _repl(match: re.Match[str]) -> str:
        s, e = match.start(), match.end()
        if s > 0 and text[s - 1] in _HOME_LEFT_BLOCK_CHARS:
            return match.group(0)
        if e < n and text[e] not in _HOME_RIGHT_BOUNDARY_CHARS:
            return match.group(0)
        return "~"

    return pat.sub(_repl, text)


def scrub_home_dir(text: str) -> str:
    """Replace the local user's home directory path (long & Windows 8.3 short) with `~` at path boundaries."""
    if not text:
        return text
    home_path = safe_home_dir()
    if home_path is None:
        return text
    base_candidates: list[str] = [str(home_path)]
    if os.name == "nt":
        short_home = get_windows_short_path(home_path)
        if short_home and short_home not in base_candidates:
            base_candidates.append(short_home)

    variants: list[str] = []
    seen: set[str] = set()
    for base in base_candidates:
        clean_base = base.rstrip("\\/") if len(base) > 3 else base
        if not clean_base:
            continue
        for form in (
            clean_base.replace("\\", "\\\\"),
            clean_base,
            clean_base.replace("\\", "/"),
        ):
            key = form.lower() if os.name == "nt" else form
            if form and key not in seen:
                seen.add(key)
                variants.append(form)

    if not variants:
        return text
    variants.sort(key=len, reverse=True)
    case_insensitive = os.name == "nt"
    out = text
    for v in variants:
        out = _scrub_home_variant(out, v, case_insensitive=case_insensitive)
    return out


def _replace_log_with_retry(src: str | Path, dst: str | Path, *, attempts: int = 5) -> None:
    replace_file_with_retry(Path(src), Path(dst), retries=attempts, base_delay=0.02)


class _StderrFallbackHandler(logging.StreamHandler):
    """Best-effort stderr fallback handler that dynamically resolves `sys.stderr` and never crashes when None."""

    def __init__(self) -> None:
        super().__init__(stream=None)

    def emit(self, record: logging.LogRecord) -> None:
        err_stream = sys.stderr
        if err_stream is None:
            return
        try:
            msg = self.format(record)
            err_stream.write(msg + self.terminator)
            err_stream.flush()
        except Exception:
            pass


class _SafeRotatingFileHandler(RotatingFileHandler):
    """Windows-safe RotatingFileHandler using atomic `os.replace` with retry, emit backoff & stderr fallback."""

    _ROLLOVER_BACKOFF_SEC = 30.0
    _EMIT_BACKOFF_SEC = 30.0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._rollover_retry_after = 0.0
        self._emit_retry_after = 0.0
        self._fallback_attached_externally = False

    def createLock(self) -> None:
        super().createLock()
        if not isinstance(self.lock, type(threading.RLock())):
            self.lock = threading.RLock()

    def _open(self) -> Any:
        Path(self.baseFilename).parent.mkdir(parents=True, exist_ok=True)
        return super()._open()

    def _emit_stderr_fallback(self, record: logging.LogRecord) -> None:
        if self._fallback_attached_externally:
            return
        err_stream = sys.stderr
        if err_stream is None:
            return
        try:
            msg = self.format(record)
            err_stream.write(msg + "\n")
            err_stream.flush()
        except Exception:
            pass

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
        now = time.monotonic()
        if self._emit_retry_after > 0.0 and now < self._emit_retry_after:
            self._emit_stderr_fallback(record)
            return
        try:
            if self.stream is None:
                self.stream = self._open()
            if self.shouldRollover(record):
                self.doRollover()
            logging.FileHandler.emit(self, record)
            self._emit_retry_after = 0.0
            if self._fallback_attached_externally:
                _detach_fallback_handler_if_active()
                self._fallback_attached_externally = False
        except OSError:
            backoff_until = time.monotonic() + self._EMIT_BACKOFF_SEC
            self._emit_retry_after = backoff_until
            self._rollover_retry_after = backoff_until
            if self.stream is not None:
                try:
                    self.stream.close()
                except OSError:
                    pass
                self.stream = None
            self._emit_stderr_fallback(record)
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
    orig = _ORIG_EXCEPTHOOK
    if callable(orig) and orig is not _thread_excepthook:
        try:
            orig(args)
        except Exception:
            pass


def _install_excepthook() -> None:
    global _ORIG_EXCEPTHOOK, _EXCEPTHOOK_INSTALLED
    if _EXCEPTHOOK_INSTALLED:
        return
    _ORIG_EXCEPTHOOK = threading.excepthook
    threading.excepthook = _thread_excepthook
    _EXCEPTHOOK_INSTALLED = True


def _detach_fallback_handler_locked(logger: logging.Logger) -> None:
    global _FALLBACK_HANDLER
    if _FALLBACK_HANDLER is not None:
        try:
            logger.removeHandler(_FALLBACK_HANDLER)
        except Exception:
            pass
        try:
            _FALLBACK_HANDLER.close()
        except Exception:
            pass
        _FALLBACK_HANDLER = None


def _detach_fallback_handler_if_active() -> None:
    with _LOCK:
        _detach_fallback_handler_locked(logging.getLogger(LOGGER_NAME))


def setup_logging(data_dir: Path) -> Path:
    """Configure idempotent rotating file logging under `<data_dir>/logs/naiwa.log`."""
    global _ACTIVE_LOG_PATH, _ACTIVE_HANDLER, _FALLBACK_HANDLER
    log_path = (Path(data_dir).resolve() / "logs" / "naiwa.log").resolve()
    with _LOCK:
        logger = logging.getLogger(LOGGER_NAME)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        _install_excepthook()

        if _ACTIVE_LOG_PATH == log_path and _ACTIVE_HANDLER is not None and _ACTIVE_HANDLER in logger.handlers:
            return log_path

        # Close and detach any previous file/fallback handlers before attaching the new path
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
        _detach_fallback_handler_locked(logger)

        logs_unwritable = False
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            if not log_path.parent.is_dir():
                logs_unwritable = True
        except OSError:
            logs_unwritable = True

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

        if logs_unwritable:
            fb = _StderrFallbackHandler()
            fb.setLevel(logging.INFO)
            fb.addFilter(_RedactFilter())
            fb.setFormatter(_RedactingFormatter(LOG_FORMAT))
            logger.addHandler(fb)
            _FALLBACK_HANDLER = fb
            handler._fallback_attached_externally = True
        return log_path


def shutdown_logging() -> None:
    """Flush, close, and detach the active rotating log file handler and any stderr fallback."""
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
        _detach_fallback_handler_locked(logger)
        _ACTIVE_LOG_PATH = None


def get_active_log_path() -> Path | None:
    with _LOCK:
        return _ACTIVE_LOG_PATH
