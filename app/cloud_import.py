"""Five-in-one cloud config importer & live input sanitizers (zero external/WASM deps).

Supports pasting:
1. `cURL` commands (Bash, Windows CMD, PowerShell)
2. `cherrystudio://providers/api-keys?v=1&data=...` deep links
3. `chatbox://` deep links or raw JSON settings objects
4. NextChat `#/?settings=...` deep links
5. `.env` lines or plain two-line (`URL` + `Key`) snippets
"""

from __future__ import annotations

import base64
import json
import re
import shlex
import urllib.parse
from typing import Any

from app.cloud_http import (
    normalize_cloud_url,
    resolve_cloud_image_protocol,
    validate_target_url,
)

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff\u00a0]")
_FULLWIDTH_SPACE_RE = re.compile(r"[\u3000]+")
_NON_ASCII_RE = re.compile(r"[^\x21-\x7e]")
_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+|set\s+|\$env:)?([A-Z0-9_]+)\s*=\s*(.+?)\s*$", re.IGNORECASE)
_URL_IN_TEXT_RE = re.compile(
    r"https?://[^\s'\"<>`\u3000-\u303f\uff00-\uffef\u4e00-\u9fff]+",
    re.IGNORECASE,
)
_SENSITIVE_QUERY_KEYS = frozenset({"key", "api_key", "apikey", "api-key", "access_token", "token"})
_ASCII_TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-|:,./+;，；]{6,}$")
_GEMINI_MODEL_PATH_RE = re.compile(
    r"/models/([A-Za-z0-9._-]+):(?:stream)?(?:generatecontent|generateimages|predict|embedcontent)",
    re.IGNORECASE,
)
_CURL_LEAF_PATTERNS: tuple[str, ...] = (
    r"/services/aigc/video-generation/video-synthesis",
    r"/services/aigc/image2video/video-synthesis",
    r"/services/aigc/multimodal-generation/generation",
    r"/services/aigc/image2image/image-synthesis",
    r"/services/aigc/text2image/image-synthesis",
    r"/images/edits",
    r"/images/generations",
    r"/chat/completions",
    r"/video/generations",
    r"/video_generation",
    r"/videos/generations",
    r"/videos",
    r"/models/[A-Za-z0-9._-]+:(?:stream)?(?:generatecontent|generateimages|predict|embedcontent)",
    r"/models",
)
_CURL_SKIP_VALUE_FLAGS = frozenset(
    {
        "-x",
        "--proxy",
        "--socks5",
        "--socks5-hostname",
        "--socks4",
        "--socks4a",
        "--proxy-user",
        "-u",
        "--user",
        "-U",
        "-e",
        "--referer",
        "-A",
        "--user-agent",
        "-b",
        "--cookie",
        "-c",
        "--cookie-jar",
        "--resolve",
        "--connect-to",
        "-o",
        "--output",
        "--cacert",
        "--cert",
        "--key",
        "--capath",
        "-X",
        "--request",
        "-m",
        "--max-time",
        "--connect-timeout",
        "-w",
        "--write-out",
        "-D",
        "--dump-header",
        "--interface",
        "--noproxy",
        "--retry",
        "--doh-url",
        "--upload-file",
        "-T",
        "--max-redirs",
        "--limit-rate",
    }
)
_MAX_IMPORT_JSON_BYTES = 256 * 1024
_MAX_IMPORT_DEEPLINK_BYTES = 512 * 1024
_MAX_IMPORT_RAW_BYTES = 2 * 1024 * 1024
_MAX_IMPORT_JSON_DEPTH = 64


def _sanitize_model_name(raw_model: str) -> str:
    return _CTRL_CHAR_RE.sub("", str(raw_model or "")).strip()


def _exceeds_json_depth(text: str, max_depth: int = _MAX_IMPORT_JSON_DEPTH) -> bool:
    depth = 0
    in_str = False
    esc = False
    for ch in text:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in ("{", "["):
            depth += 1
            if depth > max_depth:
                return True
        elif ch in ("}", "]"):
            depth = max(0, depth - 1)
    return False


def _validate_imported_url(url: str) -> tuple[str, str | None]:
    """Reuse `cloud_http.validate_target_url` (allowing local/LAN services) to block SSRF metadata & malformed URLs."""
    raw = str(url or "")
    if not raw.strip():
        return "", None
    if _CTRL_CHAR_RE.search(raw):
        return "", "导入文本中的接口地址包含非法换行或控制字符，已自动清空。"
    clean = raw.strip()
    low = clean.lower()
    if low.startswith(("javascript:", "file:", "data:", "ftp:", "gopher:")):
        return "", "导入文本中的接口地址使用了不安全协议，已自动清空。"
    ok, reason = validate_target_url(clean, allow_loopback=True, allow_private_lan=True)
    if not ok:
        if "元数据" in reason:
            return "", "导入文本中的接口地址指向云元数据地址，已出于安全原因拦截清空。"
        if "账号密码" in reason:
            return "", "导入文本中的接口地址包含内嵌账号密码，出于安全考虑已清空。"
        if "http 或 https" in reason:
            return "", "导入文本中的接口地址仅支持 http 或 https，已自动清空。"
        return "", f"导入文本中的接口地址未通过安全校验（{reason}），已自动清空。"
    return clean, None


def _extract_and_strip_query_secrets(
    url: str,
    api_key: str = "",
    auth_mode: str = "auto",
) -> tuple[str, str, str]:
    """Extract `?key=`/`?api_key=` into `api_key` and ALWAYS strip sensitive query params from `api_base`."""
    raw = (url or "").strip()
    if not raw or _CTRL_CHAR_RE.search(raw) or "?" not in raw:
        return raw, api_key, auth_mode
    has_exact_hash = raw.endswith("#")
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw, api_key, auth_mode
    if not parsed.query:
        return raw, api_key, auth_mode
    kept_q: list[tuple[str, str]] = []
    eff_key = api_key
    eff_auth = auth_mode
    for qk, qv in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
        if qk.lower() in _SENSITIVE_QUERY_KEYS:
            if qv and not eff_key:
                eff_key = qv
                eff_auth = "query_key"
            # Always drop sensitive query keys from api_base even when Authorization header exists!
            continue
        if qk.lower() == "api-version":
            kept_q.append((qk, qv))
    cleaned = urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(kept_q), parsed.fragment)
    )
    if has_exact_hash and not parsed.fragment:
        cleaned += "#"
    return cleaned, eff_key, eff_auth


def _strip_env_inline_comment(val: str) -> str:
    """Strip unquoted trailing `# comment` in `.env` lines without breaking trailing `#` direct URLs."""
    s = val.strip()
    if not s:
        return ""
    if s[0] in ('"', "'"):
        q = s[0]
        if q == '"':
            out: list[str] = []
            i = 1
            n = len(s)
            while i < n:
                ch = s[i]
                if ch == "\\" and i + 1 < n:
                    nxt = s[i + 1]
                    if nxt in ('"', "\\"):
                        out.append(nxt)
                    else:
                        out.append(ch)
                        out.append(nxt)
                    i += 2
                    continue
                if ch == '"':
                    return "".join(out).strip()
                out.append(ch)
                i += 1
        else:
            end = s.find(q, 1)
            if end != -1:
                return s[1:end].strip()
    m = re.search(r"\s+#", s)
    if m:
        s = s[: m.start()].rstrip()
    return s.strip().strip('"').strip("'")


def _strip_markdown_fences(text: str) -> str:
    lines = text.splitlines()
    if lines and lines[0].strip().startswith("```"):
        lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
    return "\n".join(lines).strip()


def sanitize_api_key(raw: str, key_pool_mode: str = "client_rotate") -> dict[str, Any]:
    """Strip whitespace/zero-width/full-width chars, normalize multi-key delimiters & auth prefixes, flag non-ASCII."""
    orig = str(raw or "")
    cleaned = orig.strip()
    while len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
        cleaned = cleaned[1:-1].strip()
    mode = (key_pool_mode or "client_rotate").strip().lower()
    had_ws = False
    had_pool_norm = False
    had_prefix = False
    if "\r" in cleaned or "\n" in cleaned or _ZERO_WIDTH_RE.search(cleaned) or _FULLWIDTH_SPACE_RE.search(cleaned):
        had_ws = True
    cleaned = _ZERO_WIDTH_RE.sub("", cleaned)
    cleaned = _FULLWIDTH_SPACE_RE.sub("", cleaned)

    if mode != "raw_passthrough":
        # Split on unescaped pool separators while honoring `\,` / `\\` / `\;` escapes (aligned with split_key_pool)
        seps = {",", "，", ";", "；", "\r", "\n"}
        non_comma_seps = {"，", ";", "；", "\r", "\n"}
        escapable = {"\\", ",", "，", ";", "；"}
        raw_items: list[str] = []
        buf: list[str] = []
        saw_unescaped_sep = False
        i = 0
        n = len(cleaned)
        while i < n:
            ch = cleaned[i]
            if ch == "\\" and i + 1 < n and cleaned[i + 1] in escapable:
                buf.append(ch)
                buf.append(cleaned[i + 1])
                i += 2
                continue
            if ch in seps:
                saw_unescaped_sep = True
                if ch in non_comma_seps:
                    had_pool_norm = True
                    had_ws = True
                raw_items.append("".join(buf))
                buf = []
                i += 1
                continue
            buf.append(ch)
            i += 1
        raw_items.append("".join(buf))

        norm_items: list[str] = []
        for item in raw_items:
            part = item.strip()
            if not part:
                if saw_unescaped_sep:
                    had_ws = True
                continue
            next_part = re.sub(r"^(?:(?:bearer|key|token)[\s\u00a0\u3000]+)+", "", part, flags=re.IGNORECASE)
            if next_part != part:
                had_prefix = True
                part = next_part.strip()
            if "\t" in part:
                part = re.sub(r"\t+", "", part).strip()
                had_ws = True
            if part != item:
                had_ws = True
            if part:
                norm_items.append(part)
        norm_pool = ",".join(norm_items)
        if norm_pool != cleaned and not had_pool_norm and not had_prefix:
            had_ws = True
        cleaned = norm_pool
    else:
        part = cleaned
        next_part = re.sub(r"^(?:(?:bearer|key|token)[\s\u00a0\u3000]+)+", "", part, flags=re.IGNORECASE)
        if next_part != part:
            had_prefix = True
            part = next_part.strip()
        if "\t" in part:
            part = re.sub(r"\t+", "", part).strip()
            had_ws = True
        if part != cleaned and not had_prefix:
            had_ws = True
        cleaned = part

    bad_chars: list[dict[str, Any]] = []
    for idx, ch in enumerate(cleaned):
        if _NON_ASCII_RE.match(ch):
            bad_chars.append({"index": idx, "char": ch, "codepoint": f"U+{ord(ch):04X}"})

    warnings: list[str] = []
    if had_pool_norm:
        warnings.append("已将多行或中文逗号分隔的多把密钥自动规范为英文逗号分隔格式。")
    elif had_ws:
        warnings.append("已自动清除密钥中混入的换行、零宽字符、多余空格或全角空格。")
    if had_prefix:
        warnings.append("已自动去掉密钥开头重复的 Bearer/Key/Token 前缀。")
    if bad_chars:
        ws_only = all(ord(c["char"]) <= 0x20 or ord(c["char"]) == 0x7F for c in bad_chars)
        pos_desc = "、".join(f"第 {c['index'] + 1} 位 ({c['codepoint']})" for c in bad_chars[:4])
        if ws_only:
            warnings.append(f"密钥中存在多余空格或不可见控制字符：{pos_desc}，请检查是否多粘贴了空格。")
        else:
            warnings.append(f"密钥中存在非法可见字符：{pos_desc}，请核对是否误粘贴了中文或同形字。")
    return {
        "key": cleaned,
        "valid": not bad_chars,
        "had_cleanup": had_ws or had_prefix or had_pool_norm,
        "bad_chars": bad_chars,
        "warnings": warnings,
    }


def _redact_url_for_warning(url: str) -> str:
    """Mask embedded credentials and sensitive query tokens before echoing a normalized URL in warnings."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
        netloc = parsed.netloc
        if "@" in netloc:
            netloc = "***@" + netloc.rsplit("@", 1)[1]
        if parsed.query:
            red_q = [
                (qk, qv if qk.lower() == "api-version" else "***")
                for qk, qv in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            ]
            query = urllib.parse.urlencode(red_q, safe="*")
        else:
            query = ""
        return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, query, parsed.fragment))
    except ValueError:
        return ""


def _trim_plain_url_tail(raw_url: str) -> str:
    """Strip trailing prose punctuation and unmatched closing brackets while preserving trailing `#` exact-URL marker."""
    u = (raw_url or "").strip()
    while u and u[-1] in ".,;:!?'\"`":
        u = u[:-1]
    while u:
        if u.endswith(")") and u.count(")") > u.count("("):
            u = u[:-1]
        elif u.endswith("]") and u.count("]") > u.count("["):
            u = u[:-1]
        elif u[-1] in ".,;:!?'\"`":
            u = u[:-1]
        else:
            break
    return u


def sanitize_base_url(raw: str, *, exact_url: bool = False) -> dict[str, Any]:
    """Fix capitalized schemes, strip web admin paths, collapse `//` and deduplicate `/v1/v1`."""
    raw_str = str(raw or "")
    if _CTRL_CHAR_RE.search(raw_str):
        return {"url": "", "exact_url": False, "warnings": ["接口地址包含非法换行或控制字符。"]}
    orig = raw_str.strip()
    norm, is_exact = normalize_cloud_url(orig, exact_url=exact_url, strip_admin_suffix=True)
    warnings: list[str] = []
    if orig and orig.rstrip("/") != norm:
        if orig.endswith("#"):
            warnings.append("已识别末尾 # 号，将严格按原样直连，不自动拼接后缀。")
        else:
            safe_disp = _redact_url_for_warning(norm)
            if safe_disp:
                warnings.append(f"已自动修正接口地址为：{safe_disp}")
            else:
                warnings.append("已自动修正接口地址格式。")
    return {"url": norm, "exact_url": is_exact, "warnings": warnings}


def _infer_protocol_and_auth(url: str, model: str, auth_hint: str = "") -> tuple[str, str]:
    clean_u = (url or "").strip()
    auth_mode = auth_hint or "auto"
    if not clean_u:
        return "auto", auth_mode
    try:
        parsed = urllib.parse.urlsplit(clean_u)
    except ValueError:
        return "auto", auth_mode
    host_low = (parsed.hostname or "").strip().rstrip(".").lower()
    path_low = (parsed.path or "").lower()
    low_m = (model or "").lower()
    try:
        port = parsed.port
    except ValueError:
        port = None

    if host_low == "openrouter.ai" or host_low.endswith(".openrouter.ai"):
        return "openai_chat", "bearer"
    if host_low == "generativelanguage.googleapis.com" and "/openai" not in path_low:
        return "gemini_native", "x_goog_api_key"
    if (
        host_low in ("dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com", "maas.qianwenaiapi.com")
        or host_low.endswith(".maas.aliyuncs.com")
    ):
        if "/compatible-mode" in path_low:
            proto = resolve_cloud_image_protocol(clean_u, model, "auto")
            return proto, "bearer"
        return "dashscope_image", "bearer"
    if (
        host_low == "volces.com"
        or host_low.endswith(".volces.com")
        or host_low == "bytepluses.com"
        or host_low.endswith(".bytepluses.com")
    ):
        return "openai_generations", "bearer"
    if (
        host_low in ("siliconflow.cn", "siliconflow.com")
        or host_low.endswith(".siliconflow.cn")
        or host_low.endswith(".siliconflow.com")
    ):
        return "openai_generations", "bearer"
    if host_low == "bfl.ai" or host_low.endswith(".bfl.ai"):
        return "bfl_flux", "x_key"
    if host_low == "fal.run" or host_low.endswith(".fal.run") or host_low == "fal.ai" or host_low.endswith(".fal.ai"):
        return "fal_queue", "key"
    if host_low == "pollinations.ai" or host_low.endswith(".pollinations.ai"):
        return "pollinations", ("none" if auth_mode == "auto" else auth_mode)
    if port == 8188 or path_low.rstrip("/").endswith("/prompt"):
        return "comfyui", ("none" if auth_mode == "auto" else auth_mode)
    if host_low == "open.bigmodel.cn" or host_low.endswith(".bigmodel.cn"):
        return "openai_generations", ("bearer" if auth_mode == "auto" else auth_mode)
    if re.search(r"/chat/completions(?:/|$)", path_low):
        return "openai_chat", auth_mode
    if re.search(r"/images/edits(?:/|$)", path_low):
        return "openai_edits", auth_mode
    if re.search(r"/images/generations(?:/|$)", path_low):
        return "openai_generations", auth_mode
    if re.search(r"/v1beta(?:/|$)", path_low) and "/openai" not in path_low:
        return "gemini_native", ("x_goog_api_key" if auth_mode == "auto" else auth_mode)
    if any(k in low_m for k in ("dall-e-3", "flux", "sd3", "cogview")):
        return "openai_generations", auth_mode
    if "dall-e-2" in low_m or "gpt-image" in low_m:
        return "openai_edits", auth_mode
    return "auto", auth_mode


def _decode_bash_ansi_c_quotes(text: str) -> str:
    hex_digits = "0123456789abcdefABCDEF"
    oct_digits = "01234567"
    esc_map = {
        "a": "\a",
        "b": "\b",
        "e": "\x1b",
        "E": "\x1b",
        "f": "\f",
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "v": "\v",
        "\\": "\\",
        "'": "'",
        '"': '"',
        "?": "?",
    }

    def _flush_raw_bytes(buf: bytearray, out: list[str]) -> None:
        if not buf:
            return
        try:
            out.append(bytes(buf).decode("utf-8"))
        except UnicodeDecodeError:
            out.append(bytes(buf).decode("latin-1"))
        buf.clear()

    def _decode_inner(inner: str) -> str:
        out: list[str] = []
        raw_byte_buf = bytearray()
        i = 0
        n = len(inner)
        while i < n:
            ch = inner[i]
            if ch == "\\" and i + 1 < n:
                nxt = inner[i + 1]
                if nxt == "x":
                    j = i + 2
                    while j < n and j < i + 4 and inner[j] in hex_digits:
                        j += 1
                    if j > i + 2:
                        raw_byte_buf.append(int(inner[i + 2 : j], 16))
                        i = j
                        continue
                elif nxt in ("u", "U"):
                    max_len = 4 if nxt == "u" else 8
                    j = i + 2
                    while j < n and j < i + 2 + max_len and inner[j] in hex_digits:
                        j += 1
                    if j > i + 2:
                        cp = int(inner[i + 2 : j], 16)
                        if 0 <= cp <= 0x10FFFF and not (0xD800 <= cp <= 0xDFFF):
                            _flush_raw_bytes(raw_byte_buf, out)
                            out.append(chr(cp))
                            i = j
                            continue
                elif nxt in oct_digits:
                    # Support both standard bash `\NNN` (1-3 octal digits) and `\0NNN` (leading 0 + up to 3 octal digits)
                    start_oct = i + 2 if (nxt == "0" and i + 2 < n and inner[i + 2] in oct_digits) else i + 1
                    j = start_oct
                    while j < n and j < start_oct + 3 and inner[j] in oct_digits:
                        j += 1
                    val = int(inner[start_oct:j], 8) & 0xFF
                    raw_byte_buf.append(val)
                    i = j
                    continue
                elif nxt in esc_map:
                    _flush_raw_bytes(raw_byte_buf, out)
                    out.append(esc_map[nxt])
                    i += 2
                    continue
            _flush_raw_bytes(raw_byte_buf, out)
            out.append(ch)
            i += 1
        _flush_raw_bytes(raw_byte_buf, out)
        decoded = "".join(out)
        # Re-quote safely as POSIX single-quoted literal for shlex.split
        return "'" + decoded.replace("'", "'\"'\"'") + "'"

    # Decode `$'...'` in O(N) ONLY outside existing single/double quotes
    res: list[str] = []
    in_sq = False
    in_dq = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_sq:
            res.append(ch)
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if in_dq:
            if ch == "\\" and i + 1 < n:
                res.append(ch)
                res.append(text[i + 1])
                i += 2
                continue
            res.append(ch)
            if ch == '"':
                in_dq = False
            i += 1
            continue
        if ch == "'":
            in_sq = True
            res.append(ch)
            i += 1
            continue
        if ch == '"':
            in_dq = True
            res.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            res.append(ch)
            res.append(text[i + 1])
            i += 2
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "'":
            j = i + 2
            found_end = -1
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == "'":
                    found_end = j
                    break
                j += 1
            if found_end != -1:
                res.append(_decode_inner(text[i + 2 : found_end]))
                i = found_end + 1
                continue
            res.append(text[i:])
            break
        res.append(ch)
        i += 1
    return "".join(res)


def _has_powershell_doubled_quotes(text: str) -> bool:
    """Detect PowerShell doubled-quote JSON strings such as `-d \"{""model"":""flux""}\"` outside single quotes."""
    in_sq = False
    in_dq = False
    dq_start = -1
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if in_dq:
            if ch == "\\" and i + 1 < n and text[i + 1] in ('"', "\\"):
                i += 2
                continue
            if ch == '"':
                if i + 1 < n and text[i + 1] == '"':
                    # Two consecutive quotes inside a double-quoted token with JSON punctuation indicates PS `""`
                    prev_ch = text[i - 1] if i > dq_start + 1 else ""
                    next_ch = text[i + 2] if i + 2 < n else ""
                    if prev_ch in ("{", ":", ",", "[") or next_ch in ("}", ":", ",", "]"):
                        return True
                    i += 2
                    continue
                in_dq = False
            i += 1
            continue
        if ch == "'":
            in_sq = True
        elif ch == '"':
            in_dq = True
            dq_start = i
        i += 1
    return False


def _unescape_powershell_quotes(text: str) -> str:
    """Convert PowerShell backtick and doubled-quote escapes while leaving `'...'` single-quoted literals untouched."""
    out: list[str] = []
    in_dq = False
    in_sq = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_sq:
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    out.append("'\"'\"'")
                    i += 2
                    continue
                in_sq = False
            out.append(ch)
            i += 1
            continue
        if not in_dq and ch == "'":
            in_sq = True
            out.append(ch)
            i += 1
            continue
        if ch == "`" and i + 1 < n:
            j = i + 1
            while j < n and text[j] in (" ", "\t"):
                j += 1
            if j < n and text[j] in ("\r", "\n"):
                out.append(" ")
                i = j + (2 if (text[j] == "\r" and j + 1 < n and text[j + 1] == "\n") else 1)
                continue
            nxt = text[i + 1]
            if nxt == '"':
                out.append(r'\"' if in_dq else '"')
                i += 2
                continue
            if nxt == "'":
                out.append("'")
                i += 2
                continue
            if nxt == "`":
                out.append("`")
                i += 2
                continue
        if in_dq:
            if ch == '"' and i + 1 < n and text[i + 1] == '"':
                out.append(r'\"')
                i += 2
                continue
            if ch == '"':
                in_dq = False
                out.append('"')
                i += 1
                continue
            if ch == "\\":
                # Backslash is always literal in PowerShell `"..."`; escape it so POSIX shlex preserves it
                out.append("\\\\")
                i += 1
                continue
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_dq = True
            out.append('"')
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _has_unquoted_cmd_caret_escape(text: str) -> bool:
    """Return True when CMD-style `^<special>` appears outside POSIX `'...'` and bare `"..."` strings."""
    in_sq = False
    in_dq = False
    i = 0
    n = len(text)
    specials = "\"'{}&|<>%\\^"
    while i < n:
        ch = text[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if in_dq:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_dq = False
            i += 1
            continue
        if ch == "'":
            in_sq = True
            i += 1
            continue
        if ch == '"':
            in_dq = True
            i += 1
            continue
        if ch == "^" and i + 1 < n and text[i + 1] in specials:
            return True
        i += 1
    return False


def _unescape_cmd_carets(text: str) -> str:
    """Unescape CMD caret continuations and escapes while skipping single-quoted Bash tokens."""
    out: list[str] = []
    in_sq = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_sq:
            out.append(ch)
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if ch == "'" and (i == 0 or text[i - 1] in (" ", "\t", "\r", "\n", "=")):
            in_sq = True
            out.append(ch)
            i += 1
            continue
        if ch == "^" and i + 1 < n:
            j = i + 1
            while j < n and text[j] in (" ", "\t"):
                j += 1
            if j < n and text[j] in ("\r", "\n"):
                out.append(" ")
                i = j + (2 if (text[j] == "\r" and j + 1 < n and text[j + 1] == "\n") else 1)
                continue
            out.append(text[i + 1])
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _normalize_curl_shell_syntax(text: str) -> str:
    cleaned = _strip_markdown_fences(text.strip())
    # Drop only leading comment/blank lines before checking prompt prefix
    raw_lines = cleaned.splitlines()
    start_idx = 0
    while start_idx < len(raw_lines):
        st = raw_lines[start_idx].strip()
        if not st or st.startswith("#"):
            start_idx += 1
        else:
            break
    cleaned = "\n".join(raw_lines[start_idx:]).strip()
    cleaned = re.sub(r"^\$\s+", "", cleaned)

    is_powershell = bool(
        re.search(r"`(?:[ \t]*\r?\n|\"|'|`)", cleaned)
        or _has_powershell_doubled_quotes(cleaned)
    )
    has_cmd_cont = bool(re.search(r"\^[ \t]*\r?\n", cleaned))
    has_posix_sq = bool(re.search(r"(?:^|[\s=])'[^'\r\n]*'", cleaned))
    is_cmd = (not is_powershell) and (
        has_cmd_cont or ((not has_posix_sq) and _has_unquoted_cmd_caret_escape(cleaned))
    )

    if is_powershell:
        cleaned = _unescape_powershell_quotes(cleaned)
    if is_cmd:
        cleaned = _unescape_cmd_carets(cleaned)

    cleaned = re.sub(r"\\[ \t]*\r?\n", " ", cleaned)
    if not is_powershell and not is_cmd:
        cleaned = _decode_bash_ansi_c_quotes(cleaned)
    return cleaned


def _expand_compact_curl_tokens(tokens: list[str]) -> list[str]:
    out: list[str] = []
    for tok in tokens:
        if len(tok) > 2 and tok[:2] in ("-H", "-d", "-F", "-X", "-e", "-A", "-b", "-u", "-x", "-o") and not tok.startswith("--"):
            out.append(tok[:2])
            out.append(tok[2:])
        else:
            out.append(tok)
    return out


def _extract_model_from_body_str(body_str: str, existing_model: str, existing_key: str) -> tuple[str, str]:
    model = existing_model
    api_key = existing_key
    s = (body_str or "").strip()
    if not s:
        return model, api_key
    if s.startswith("{"):
        try:
            body_obj = json.loads(s)
            if isinstance(body_obj, dict):
                if body_obj.get("model") and isinstance(body_obj["model"], str):
                    model = body_obj["model"].strip()
                if not api_key:
                    for jk in ("apiKey", "api_key", "apikey"):
                        if isinstance(body_obj.get(jk), str) and body_obj[jk].strip():
                            api_key = body_obj[jk].strip()
                            break
        except (ValueError, RecursionError):
            pass
        return model, api_key
    # Fallback: form-urlencoded payload (`model=xxx&prompt=...`)
    try:
        pairs = urllib.parse.parse_qsl(s, keep_blank_values=False)
        for pk, pv in pairs:
            if pk.lower() == "model" and pv.strip() and not model:
                model = pv.strip()
            elif pk.lower() in ("api_key", "apikey") and pv.strip() and not api_key:
                api_key = pv.strip()
    except ValueError:
        pass
    return model, api_key


def _fallback_split_curl_tokens(cleaned: str) -> list[str]:
    """Fallback tokenizer preserving balanced & empty quoted tokens when a cURL command has a trailing unclosed quote."""
    tokens: list[str] = []
    buf: list[str] = []
    in_token = False
    quote: str | None = None
    i = 0
    n = len(cleaned)
    while i < n:
        ch = cleaned[i]
        if quote is not None:
            if ch == "\\" and quote == '"' and i + 1 < n:
                nxt = cleaned[i + 1]
                # Match POSIX shlex double-quote rules: only unescape `\"` and `\\` so JSON `\n`/`\u` stays intact
                if nxt in ('"', "\\"):
                    buf.append(nxt)
                    i += 2
                    continue
            if ch == quote:
                quote = None
                i += 1
                continue
            buf.append(ch)
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            in_token = True
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(cleaned[i + 1])
            in_token = True
            i += 2
            continue
        if ch.isspace():
            if in_token:
                tokens.append("".join(buf))
                buf = []
                in_token = False
            i += 1
            continue
        buf.append(ch)
        in_token = True
        i += 1
    if in_token:
        tokens.append("".join(buf))
    return tokens


def _parse_curl(text: str) -> dict[str, Any]:
    cleaned = _normalize_curl_shell_syntax(text)
    try:
        raw_tokens = shlex.split(cleaned)
    except ValueError:
        raw_tokens = _fallback_split_curl_tokens(cleaned)
    tokens = _expand_compact_curl_tokens(raw_tokens)

    url = ""
    api_key = ""
    auth_mode = "auto"
    model = ""
    bodies: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in _CURL_SKIP_VALUE_FLAGS and i + 1 < len(tokens):
            i += 2
            continue
        if "=" in tok and tok.startswith("--") and tok.split("=", 1)[0] in _CURL_SKIP_VALUE_FLAGS:
            i += 1
            continue
        if tok == "--oauth2-bearer" and i + 1 < len(tokens):
            api_key = tokens[i + 1].strip()
            auth_mode = "bearer"
            i += 2
            continue
        if tok.startswith("--oauth2-bearer="):
            api_key = tok.split("=", 1)[1].strip()
            auth_mode = "bearer"
            i += 1
            continue

        saw_hdr = False
        hdr = ""
        if tok in ("-H", "--header") and i + 1 < len(tokens):
            hdr = tokens[i + 1]
            i += 2
            saw_hdr = True
        elif tok.startswith("--header="):
            hdr = tok[len("--header=") :]
            i += 1
            saw_hdr = True
        if saw_hdr:
            if ":" in hdr:
                hk, hv = hdr.split(":", 1)
                hk_l, hv_s = hk.strip().lower(), hv.strip()
                if hk_l == "authorization":
                    low_v = hv_s.lower()
                    if low_v.startswith("bearer "):
                        api_key, auth_mode = hv_s[7:].strip(), "bearer"
                    elif low_v.startswith("key "):
                        api_key, auth_mode = hv_s[4:].strip(), "key"
                    elif low_v.startswith("token "):
                        api_key, auth_mode = hv_s[6:].strip(), "token"
                    elif low_v.startswith("appcode "):
                        api_key, auth_mode = hv_s[8:].strip(), "appcode"
                    else:
                        api_key, auth_mode = hv_s, "raw"
                elif hk_l == "x-api-key":
                    api_key, auth_mode = hv_s, "x_api_key"
                elif hk_l == "api-key":
                    api_key, auth_mode = hv_s, "api_key"
                elif hk_l == "x-goog-api-key":
                    api_key, auth_mode = hv_s, "x_goog_api_key"
                elif hk_l == "x-key":
                    api_key, auth_mode = hv_s, "x_key"
                elif hk_l == "mj-api-secret":
                    api_key, auth_mode = hv_s, "mj_secret"
                elif hk_l == "x-cashu":
                    api_key, auth_mode = hv_s, "cashu"
                elif hk_l == "model" and not model:
                    model = hv_s
                    if auth_mode == "apikey":
                        auth_mode = "pruna_model"
                elif hk_l == "apikey":
                    api_key = hv_s
                    auth_mode = "pruna_model" if model else "apikey"
            continue

        saw_form = False
        is_form_string = False
        fval = ""
        if tok in ("-F", "--form", "--form-string") and i + 1 < len(tokens):
            is_form_string = tok == "--form-string"
            fval = tokens[i + 1]
            i += 2
            saw_form = True
        elif tok.startswith(("--form=", "--form-string=")):
            is_form_string = tok.startswith("--form-string=")
            fval = tok.split("=", 1)[1]
            i += 1
            saw_form = True
        if saw_form:
            if fval.lower().startswith("model=") and not model:
                raw_part = fval.split("=", 1)[1]
                if not is_form_string:
                    raw_part = raw_part.split(";", 1)[0]
                raw_mv = raw_part.strip().strip('"').strip("'")
                if raw_mv and not raw_mv.startswith(("@", "<")):
                    model = raw_mv
            continue
        if tok in ("-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--json") and i + 1 < len(tokens):
            bval = tokens[i + 1]
            # Never read local disk files or misparse `@/path/to/file` references as form-encoded fields
            if tok == "--data-raw" or not bval.startswith("@"):
                bodies.append(bval)
            i += 2
            continue
        if tok.startswith(("--data=", "--data-raw=", "--data-binary=", "--data-urlencode=", "--json=")):
            flag_name, bval = tok.split("=", 1)
            if flag_name == "--data-raw" or not bval.startswith("@"):
                bodies.append(bval)
            i += 1
            continue
        if tok in ("--url",) and i + 1 < len(tokens):
            url = tokens[i + 1]
            i += 2
            continue
        if tok.startswith("--url="):
            url = tok[len("--url=") :]
            i += 1
            continue
        if tok.lower().startswith(("http://", "https://")) and not url:
            url = tok
        i += 1

    # Merge/inspect multiple -d flags (JSON bodies or form-encoded pairs)
    for b_str in bodies:
        model, api_key = _extract_model_from_body_str(b_str, model, api_key)

    # Extract `?key=` and ALWAYS strip sensitive query secrets from api_base
    raw_url_for_infer = url
    orig_api_key, orig_auth_mode = api_key, auth_mode
    stripped_url, api_key, auth_mode = _extract_and_strip_query_secrets(url, api_key, auth_mode)

    is_exact_curl = False
    clean_base = stripped_url
    if stripped_url and not _CTRL_CHAR_RE.search(stripped_url):
        try:
            parsed_u = urllib.parse.urlsplit(stripped_url)
            is_exact_curl = stripped_url.endswith("#") and not parsed_u.fragment
            if parsed_u.scheme:
                path_u = parsed_u.path or ""
                # Extract Gemini model name from `/models/<name>:generateContent` before stripping!
                m_gem = _GEMINI_MODEL_PATH_RE.search(path_u)
                if m_gem and not model:
                    model = m_gem.group(1)
                if not is_exact_curl:
                    for pat in _CURL_LEAF_PATTERNS:
                        m_leaf = re.search(rf"({pat})(?:/|$)", path_u, flags=re.IGNORECASE)
                        if m_leaf:
                            path_u = path_u[: m_leaf.start()]
                            break
                    clean_base = urllib.parse.urlunsplit(
                        (parsed_u.scheme, parsed_u.netloc, path_u, parsed_u.query, parsed_u.fragment)
                    )
        except ValueError:
            clean_base = stripped_url

    base_info = sanitize_base_url(clean_base, exact_url=is_exact_curl)
    safe_u, url_warn = _validate_imported_url(base_info["url"])
    if not safe_u:
        api_key, auth_mode = orig_api_key, orig_auth_mode
    key_info = sanitize_api_key(api_key)
    model = _sanitize_model_name(model)
    # Never infer protocol from an unsafe/blocked URL!
    infer_url = (raw_url_for_infer if safe_u else "") or safe_u
    proto, eff_auth = _infer_protocol_and_auth(infer_url, model, auth_mode)
    warns = (base_info["warnings"] if safe_u else []) + ([url_warn] if url_warn else []) + key_info["warnings"]
    return {
        "source_type": "curl",
        "api_base": safe_u,
        "api_key": key_info["key"],
        "model": model,
        "protocol": proto,
        "auth_mode": eff_auth,
        "exact_url": bool(base_info.get("exact_url")) if safe_u else False,
        "warnings": warns,
    }


def _decode_json_param(val: str, *, already_unquoted: bool = False) -> dict[str, Any] | None:
    if not val or len(val) > _MAX_IMPORT_JSON_BYTES:
        return None
    raw = val.strip() if already_unquoted else urllib.parse.unquote(val).strip()
    if raw.startswith("{"):
        if _exceeds_json_depth(raw):
            return None
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else None
        except (ValueError, RecursionError):
            return None
    padded = re.sub(r"[\r\n\t]+", "", raw).replace(" ", "+").replace("-", "+").replace("_", "/")
    padded = padded.rstrip("=")
    if not padded or len(padded) % 4 == 1:
        return None
    rem = len(padded) % 4
    if rem:
        padded += "=" * (4 - rem)
    try:
        decoded = base64.b64decode(padded, validate=True).decode("utf-8", errors="strict")
        if _exceeds_json_depth(decoded):
            return None
        obj = json.loads(decoded)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _first_str(obj: dict[str, Any], keys: tuple[str, ...]) -> str:
    for k in keys:
        val = obj.get(k)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_from_json_dict(source_type: str, obj: dict[str, Any]) -> dict[str, Any]:
    raw_base = _first_str(
        obj,
        ("baseUrl", "base_url", "apiHost", "api_base", "url", "openaiUrl", "openaiApiHost"),
    )
    raw_key = _first_str(
        obj,
        ("apiKey", "api_key", "key", "token", "openaiApiKey", "openaiKey"),
    )
    raw_model = _first_str(obj, ("model", "defaultModel", "openaiModel"))
    if not raw_model and isinstance(obj.get("models"), list) and obj["models"]:
        first_m = obj["models"][0]
        if isinstance(first_m, dict) and isinstance(first_m.get("id"), str):
            raw_model = first_m["id"].strip()
        elif isinstance(first_m, str):
            raw_model = first_m.strip()

    raw_model = _sanitize_model_name(raw_model)
    orig_key = raw_key
    stripped_base, ext_key, auth_hint = _extract_and_strip_query_secrets(raw_base, raw_key, "auto")
    base_info = sanitize_base_url(stripped_base)
    safe_u, url_warn = _validate_imported_url(base_info["url"])
    eff_key = ext_key if safe_u else orig_key
    eff_auth_hint = auth_hint if safe_u else "auto"
    key_info = sanitize_api_key(eff_key)
    proto, auth_mode = _infer_protocol_and_auth(safe_u, raw_model, eff_auth_hint)
    warns = (base_info["warnings"] if safe_u else []) + ([url_warn] if url_warn else []) + key_info["warnings"]
    return {
        "source_type": source_type,
        "api_base": safe_u,
        "api_key": key_info["key"],
        "model": raw_model,
        "protocol": proto,
        "auth_mode": auth_mode,
        "exact_url": bool(base_info.get("exact_url")) if safe_u else False,
        "warnings": warns,
    }


def parse_cloud_import_text(raw_text: str) -> dict[str, Any]:
    """Parse pasted config in any of the 5 formats without third-party/WASM parsers."""
    raw_s = str(raw_text or "")
    if len(raw_s) > _MAX_IMPORT_RAW_BYTES:
        raise ValueError("导入文本体积过大，请仅粘贴服务商配置片段。")
    text = raw_s.strip()
    if not text:
        raise ValueError("请先粘贴 cURL、一键导入链接、JSON 或网址与密钥文本。")

    unfenced = _strip_markdown_fences(text)
    non_comment_lines = [ln for ln in unfenced.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    first_active = non_comment_lines[0].strip() if non_comment_lines else ""

    # 1. cURL command (only on active non-comment first line after stripping markdown fences)
    if re.match(r"^(?:\$\s+)?curl(?:\.exe)?\s+", first_active, flags=re.IGNORECASE):
        return _parse_curl(unfenced)

    head_low = unfenced[:32].lower()

    # 2. cherrystudio://providers/api-keys?v=1&data=...
    if head_low.startswith("cherrystudio://"):
        if len(unfenced) > _MAX_IMPORT_DEEPLINK_BYTES:
            raise ValueError("cherrystudio:// 导入链接体积过大，已拒绝解析。")
        try:
            parsed = urllib.parse.urlsplit(unfenced)
        except ValueError as exc:
            raise ValueError("无法解析 cherrystudio:// 导入链接格式。") from exc
        qs = urllib.parse.parse_qs(parsed.query)
        data_param = (qs.get("data") or [""])[0]
        obj = _decode_json_param(data_param, already_unquoted=True)
        if not obj:
            raise ValueError("无法解析 cherrystudio:// 导入链接中的 data 参数。")
        return _extract_from_json_dict("cherrystudio_deeplink", obj)

    # 3. chatbox:// deep link
    if head_low.startswith("chatbox://"):
        if len(unfenced) > _MAX_IMPORT_DEEPLINK_BYTES:
            raise ValueError("chatbox:// 导入链接体积过大，已拒绝解析。")
        try:
            parsed = urllib.parse.urlsplit(unfenced)
        except ValueError as exc:
            raise ValueError("无法解析 chatbox:// 导入链接格式。") from exc
        qs = urllib.parse.parse_qs(parsed.query)
        data_param = (qs.get("config") or qs.get("data") or [""])[0]
        obj = _decode_json_param(data_param, already_unquoted=True)
        if not obj:
            flat_obj: dict[str, Any] = {}
            for qk in ("apiHost", "openaiApiHost", "baseUrl", "apiKey", "openaiKey", "key", "model"):
                if qs.get(qk):
                    flat_obj[qk] = qs[qk][0]
            if flat_obj:
                obj = flat_obj
        if not obj:
            raise ValueError("无法解析 chatbox:// 导入链接。")
        return _extract_from_json_dict("chatbox_deeplink", obj)

    # 4. NextChat `#/?settings=...`
    if "settings=" in unfenced:
        if len(unfenced) > _MAX_IMPORT_DEEPLINK_BYTES:
            raise ValueError("导入链接体积过大，已拒绝解析。")
        frag = unfenced.split("#", 1)[1] if "#" in unfenced else unfenced
        qstr = frag.split("?", 1)[1] if "?" in frag else frag
        qs = urllib.parse.parse_qs(qstr)
        obj = _decode_json_param((qs.get("settings") or [""])[0], already_unquoted=True)
        if obj:
            return _extract_from_json_dict("nextchat_deeplink", obj)

    # 5. Raw JSON object (guard size & deep nesting RecursionError)
    if unfenced.startswith("{") and unfenced.endswith("}"):
        if len(unfenced) > _MAX_IMPORT_JSON_BYTES:
            raise ValueError("导入的 JSON 体积过大，请仅粘贴服务商配置片段。")
        if _exceeds_json_depth(unfenced):
            raise ValueError("导入的 JSON 嵌套过深，无法解析。")
        try:
            obj = json.loads(unfenced)
            if isinstance(obj, dict):
                return _extract_from_json_dict("json", obj)
        except RecursionError as exc:
            raise ValueError("导入的 JSON 嵌套过深，无法解析。") from exc
        except ValueError:
            pass

    # 6. `.env` snippets (expanded mainstream provider variables + E2E-06 OPENAI_IMAGE_MODEL)
    _KNOWN_ENV_KEYS = {
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
        "API_BASE",
        "BASE_URL",
        "NAIWA_CLOUD_API_BASE",
        "NAIWA_VIDEO_API_BASE",
        "GEMINI_BASE_URL",
        "DASHSCOPE_BASE_URL",
        "ARK_BASE_URL",
        "MINIMAX_BASE_URL",
        "SILICONFLOW_BASE_URL",
        "OPENROUTER_BASE_URL",
        "OPENAI_API_KEY",
        "API_KEY",
        "NAIWA_CLOUD_API_KEY",
        "NAIWA_VIDEO_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "DASHSCOPE_API_KEY",
        "ARK_API_KEY",
        "MINIMAX_API_KEY",
        "FAL_KEY",
        "BFL_API_KEY",
        "SILICONFLOW_API_KEY",
        "OPENROUTER_API_KEY",
        "OPENAI_IMAGE_MODEL",
        "OPENAI_MODEL",
        "IMAGE_MODEL",
        "VIDEO_MODEL",
        "MODEL",
        "NAIWA_CLOUD_MODEL",
        "NAIWA_VIDEO_MODEL",
    }
    env_map: dict[str, str] = {}
    for line in unfenced.splitlines():
        clean_ln = line.strip()
        if not clean_ln or clean_ln.startswith("#"):
            continue
        m = _ENV_LINE_RE.match(clean_ln)
        if m:
            env_map[m.group(1).upper()] = _strip_env_inline_comment(m.group(2))
    if env_map and any(k in _KNOWN_ENV_KEYS for k in env_map):
        raw_base = (
            env_map.get("OPENAI_BASE_URL")
            or env_map.get("OPENAI_API_BASE")
            or env_map.get("API_BASE")
            or env_map.get("BASE_URL")
            or env_map.get("NAIWA_CLOUD_API_BASE")
            or env_map.get("NAIWA_VIDEO_API_BASE")
            or env_map.get("GEMINI_BASE_URL")
            or env_map.get("DASHSCOPE_BASE_URL")
            or env_map.get("ARK_BASE_URL")
            or env_map.get("MINIMAX_BASE_URL")
            or env_map.get("SILICONFLOW_BASE_URL")
            or env_map.get("OPENROUTER_BASE_URL")
            or ""
        )
        raw_key = (
            env_map.get("OPENAI_API_KEY")
            or env_map.get("API_KEY")
            or env_map.get("NAIWA_CLOUD_API_KEY")
            or env_map.get("NAIWA_VIDEO_API_KEY")
            or env_map.get("GEMINI_API_KEY")
            or env_map.get("GOOGLE_API_KEY")
            or env_map.get("DASHSCOPE_API_KEY")
            or env_map.get("ARK_API_KEY")
            or env_map.get("MINIMAX_API_KEY")
            or env_map.get("FAL_KEY")
            or env_map.get("BFL_API_KEY")
            or env_map.get("SILICONFLOW_API_KEY")
            or env_map.get("OPENROUTER_API_KEY")
            or ""
        )
        raw_model = (
            env_map.get("OPENAI_IMAGE_MODEL")
            or env_map.get("OPENAI_MODEL")
            or env_map.get("IMAGE_MODEL")
            or env_map.get("VIDEO_MODEL")
            or env_map.get("MODEL")
            or env_map.get("NAIWA_CLOUD_MODEL")
            or env_map.get("NAIWA_VIDEO_MODEL")
            or ""
        )
        raw_model = _sanitize_model_name(raw_model)
        orig_key = raw_key
        stripped_base, ext_key, auth_hint = _extract_and_strip_query_secrets(raw_base, raw_key, "auto")
        base_info = sanitize_base_url(stripped_base)
        safe_u, url_warn = _validate_imported_url(base_info["url"])
        eff_key = ext_key if safe_u else orig_key
        eff_auth_hint = auth_hint if safe_u else "auto"
        key_info = sanitize_api_key(eff_key)
        proto, auth_mode = _infer_protocol_and_auth(safe_u, raw_model, eff_auth_hint)
        warns = (base_info["warnings"] if safe_u else []) + ([url_warn] if url_warn else []) + key_info["warnings"]
        return {
            "source_type": "env",
            "api_base": safe_u,
            "api_key": key_info["key"],
            "model": raw_model,
            "protocol": proto,
            "auth_mode": auth_mode,
            "exact_url": bool(base_info.get("exact_url")) if safe_u else False,
            "warnings": warns,
        }

    # 7. Plain two-line / Chinese label snippet (avoid Chinese punctuation gluing & intro prose lines)
    cleaned_lines: list[str] = []
    for ln in unfenced.splitlines():
        s = re.sub(r"^[\s>*\-•]+", "", ln).replace("`", "").replace("**", "").strip()
        if s:
            cleaned_lines.append(s)
    joined_plain = "\n".join(cleaned_lines)
    url_match = _URL_IN_TEXT_RE.search(joined_plain)
    raw_base = _trim_plain_url_tail(url_match.group(0)) if url_match else ""
    if not raw_base and re.search(r"(?:javascript|file|data|ftp|gopher):", joined_plain, flags=re.IGNORECASE):
        bad_m = re.search(r"(?:javascript|file|data|ftp|gopher):[^\s'\"<>]+", joined_plain, flags=re.IGNORECASE)
        if bad_m:
            raw_base = bad_m.group(0)
    raw_key = ""
    fallback_candidates: list[str] = []
    for ln in cleaned_lines:
        km = re.search(
            r"(?:authorization|api[\s_-]*key|密钥|令牌|token|secret)\s*[:：]\s*"
            r"(?:(?:bearer|key|token)[ \t]+)*"
            r"([^\s，。；,;（）()【】\[\]]+"
            r"(?:[ \t]*[,，;；][ \t]*(?:(?:bearer|key|token)[ \t]+)*[^\s，。；,;（）()【】\[\]\u4e00-\u9fff]+)*)",
            ln,
            flags=re.IGNORECASE,
        )
        if km and km.group(1).strip():
            raw_key = km.group(1).strip()
            break
        if raw_base and raw_base in ln:
            continue
        if re.match(r"^(?:接口地址|地址|base[\s_-]*url|url|endpoint)\s*[:：]", ln, flags=re.IGNORECASE):
            continue
        # Skip obvious Chinese/intro prose lines ending with colon (allow CJK comma/semicolon & zero-width/full-width chars)
        ln_check = _FULLWIDTH_SPACE_RE.sub("", _ZERO_WIDTH_RE.sub("", ln))
        if ln_check.endswith((":", "：")) or any(ord(ch) > 127 and ch not in "，；" for ch in ln_check):
            continue
        fallback_candidates.append(ln)
    if not raw_key:
        for cand in fallback_candidates:
            cand_check = _FULLWIDTH_SPACE_RE.sub("", _ZERO_WIDTH_RE.sub("", cand)).strip()
            if _ASCII_TOKEN_RE.match(cand_check):
                raw_key = cand.strip()
                break
        if not raw_key and fallback_candidates:
            raw_key = fallback_candidates[0]
    if not raw_base and not raw_key:
        raise ValueError("未能从粘贴文本中识别出接口地址或密钥。")
    orig_key = raw_key
    stripped_base, ext_key, auth_hint = _extract_and_strip_query_secrets(raw_base, raw_key, "auto")
    base_info = sanitize_base_url(stripped_base)
    safe_u, url_warn = _validate_imported_url(base_info["url"])
    eff_key = ext_key if safe_u else orig_key
    eff_auth_hint = auth_hint if safe_u else "auto"
    key_info = sanitize_api_key(eff_key)
    proto, auth_mode = _infer_protocol_and_auth(safe_u, "", eff_auth_hint)
    warns = (base_info["warnings"] if safe_u else []) + ([url_warn] if url_warn else []) + key_info["warnings"]
    return {
        "source_type": "plain_text",
        "api_base": safe_u,
        "api_key": key_info["key"],
        "model": "",
        "protocol": proto,
        "auth_mode": auth_mode,
        "exact_url": bool(base_info.get("exact_url")) if safe_u else False,
        "warnings": warns,
    }
