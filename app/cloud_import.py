"""Five-in-one cloud config importer & live input sanitizers (zero external/WASM deps).

Supports pasting:
1. `cURL` commands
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

from app.cloud_http import normalize_cloud_url

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff\u00a0]")
_FULLWIDTH_SPACE_RE = re.compile(r"[\u3000]+")
_NON_ASCII_RE = re.compile(r"[^\x21-\x7e]")
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+|set\s+|\$env:)?([A-Z0-9_]+)\s*=\s*(.+?)\s*$", re.IGNORECASE)
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s'\"<>`]+", re.IGNORECASE)


def _validate_imported_url(url: str) -> tuple[str, str | None]:
    """Reject non-http(s), embedded userinfo, and metadata IPs from pasted import configs."""
    clean = (url or "").strip()
    if not clean:
        return "", None
    low = clean.lower()
    if low.startswith(("javascript:", "file:", "data:", "ftp:", "gopher:")):
        return "", "导入文本中的接口地址使用了不安全协议，已自动清空。"
    try:
        parsed = urllib.parse.urlsplit(clean)
    except ValueError:
        return "", "导入文本中的接口地址格式异常，已自动清空。"
    if parsed.scheme.lower() not in ("http", "https"):
        return "", "导入文本中的接口地址仅支持 http 或 https，已自动清空。"
    if parsed.username is not None or parsed.password is not None:
        return "", "导入文本中的接口地址包含内嵌账号密码，出于安全考虑已清空。"
    host = (parsed.hostname or "").strip().lower()
    if host in ("169.254.169.254", "metadata.google.internal"):
        return "", "导入文本中的接口地址指向云元数据地址，已出于安全原因拦截清空。"
    return clean, None


def _strip_env_inline_comment(val: str) -> str:
    """Strip unquoted trailing `# comment` in `.env` lines without breaking trailing `#` direct URLs."""
    s = val.strip()
    if not s:
        return ""
    if s[0] in ('"', "'"):
        q = s[0]
        end = s.find(q, 1)
        if end != -1:
            return s[1:end].strip()
    # Keep trailing `#` immediately after URL path (exact_url marker), only strip ` # ...` whitespace comments
    m = re.search(r"\s+#", s)
    if m:
        s = s[: m.start()].rstrip()
    return s.strip().strip('"').strip("'")


def sanitize_api_key(raw: str) -> dict[str, Any]:
    """Strip whitespace/zero-width/full-width chars, deduplicate `Bearer `, normalize comma pools, flag non-ASCII."""
    orig = str(raw or "")
    cleaned = orig.strip().strip('"').strip("'")
    had_ws = False
    if "\r" in cleaned or "\n" in cleaned or _ZERO_WIDTH_RE.search(cleaned) or _FULLWIDTH_SPACE_RE.search(cleaned):
        had_ws = True
    cleaned = _ZERO_WIDTH_RE.sub("", cleaned)
    cleaned = _FULLWIDTH_SPACE_RE.sub("", cleaned)
    cleaned = re.sub(r"[\r\n]+", "", cleaned).strip()

    had_bearer = False
    next_cleaned = re.sub(r"^(?:bearer[\s\u00a0\u3000]+)+", "", cleaned, flags=re.IGNORECASE)
    if next_cleaned != cleaned:
        had_bearer = True
        cleaned = next_cleaned.strip()
    cleaned = re.sub(r"\t+", "", cleaned).strip()

    # Normalize spaces around commas for multi-key pools without flagging valid pool separators
    if "," in cleaned:
        parts = [p.strip() for p in cleaned.split(",") if p.strip()]
        norm_pool = ",".join(parts)
        if norm_pool != cleaned:
            had_ws = True
            cleaned = norm_pool

    bad_chars: list[dict[str, Any]] = []
    for idx, ch in enumerate(cleaned):
        if _NON_ASCII_RE.match(ch):
            bad_chars.append({"index": idx, "char": ch, "codepoint": f"U+{ord(ch):04X}"})

    warnings: list[str] = []
    if had_ws:
        warnings.append("已自动清除密钥中混入的换行、零宽字符、多余空格或全角空格。")
    if had_bearer:
        warnings.append("已自动去掉密钥开头重复的 Bearer 前缀。")
    if bad_chars:
        pos_desc = "、".join(f"第 {c['index'] + 1} 位 ({c['codepoint']})" for c in bad_chars[:4])
        warnings.append(f"密钥中存在非法可见字符：{pos_desc}，请核对是否误粘贴了中文或同形字。")
    return {
        "key": cleaned,
        "valid": not bad_chars,
        "had_cleanup": had_ws or had_bearer,
        "bad_chars": bad_chars,
        "warnings": warnings,
    }


def sanitize_base_url(raw: str, *, exact_url: bool = False) -> dict[str, Any]:
    """Fix capitalized schemes, strip web admin paths, collapse `//` and deduplicate `/v1/v1`."""
    orig = (raw or "").strip()
    norm, is_exact = normalize_cloud_url(orig, exact_url=exact_url, strip_admin_suffix=True)
    warnings: list[str] = []
    if orig and orig.rstrip("/") != norm:
        if orig.endswith("#"):
            warnings.append("已识别末尾 # 号，将严格按原样直连，不自动拼接后缀。")
        else:
            warnings.append(f"已自动修正接口地址为：{norm}")
    return {"url": norm, "exact_url": is_exact, "warnings": warnings}


def _infer_protocol_and_auth(url: str, model: str, auth_hint: str = "") -> tuple[str, str]:
    low_u = (url or "").lower()
    low_m = (model or "").lower()
    auth_mode = auth_hint or "auto"
    if "openrouter.ai" in low_u:
        return "openai_chat", "bearer"
    if "generativelanguage.googleapis.com" in low_u and "/openai" not in low_u:
        return "gemini_native", "x_goog_api_key"
    if "dashscope" in low_u or "maas.aliyuncs.com" in low_u:
        return "dashscope_image", "bearer"
    if "ark." in low_u or "volces.com" in low_u or "bytepluses.com" in low_u:
        return "openai_generations", "bearer"
    if "siliconflow" in low_u:
        return "openai_generations", "bearer"
    if "api.bfl.ai" in low_u:
        return "bfl_flux", "x_key"
    if "queue.fal.run" in low_u or "fal.run" in low_u:
        return "fal_queue", "key"
    if "chat/completions" in low_u:
        return "openai_chat", auth_mode
    if "images/generations" in low_u or any(k in low_m for k in ("dall-e", "flux", "sd3", "cogview")):
        return "openai_generations", auth_mode
    return "auto", auth_mode


def _parse_curl(text: str) -> dict[str, Any]:
    # Support Windows CMD line continuation (^), Bash ($'...'), leading prompt ($ ), curl.exe
    cleaned = text.strip()
    cleaned = re.sub(r"^\$\s+", "", cleaned)
    cleaned = cleaned.replace("\\\r\n", " ").replace("\\\n", " ").replace("^\r\n", " ").replace("^\n", " ")
    # Unescape Windows CMD caret quotes (`^"` -> `"`) and bash ANSI-C single-quoted strings (`$'...'` -> `'...'`)
    cleaned = re.sub(r"\^([\"'^&|<>])", r"\1", cleaned)
    cleaned = re.sub(r"\$'((?:\\.|[^'])*)'", r"'\1'", cleaned)
    try:
        tokens = shlex.split(cleaned)
    except ValueError:
        tokens = cleaned.split()

    url = ""
    api_key = ""
    auth_mode = "auto"
    model = ""
    body_str = ""
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        # Skip proxy flags so proxy URL is NEVER mistaken for API base URL!
        if tok in ("-x", "--proxy", "--socks5", "--socks5-hostname") and i + 1 < len(tokens):
            i += 2
            continue
        if tok.startswith(("--proxy=", "-x=")):
            i += 1
            continue
        # Handle `--header=K: V` and `--data=...` / `--url=...`
        hdr = ""
        if tok in ("-H", "--header") and i + 1 < len(tokens):
            hdr = tokens[i + 1]
            i += 2
        elif tok.startswith("--header="):
            hdr = tok[len("--header="):]
            i += 1
        if hdr:
            if ":" in hdr:
                hk, hv = hdr.split(":", 1)
                hk_l, hv_s = hk.strip().lower(), hv.strip()
                if hk_l == "authorization":
                    low_v = hv_s.lower()
                    if low_v.startswith("bearer "):
                        api_key = hv_s[7:].strip()
                        auth_mode = "bearer"
                    elif low_v.startswith("key "):
                        api_key = hv_s[4:].strip()
                        auth_mode = "key"
                    elif low_v.startswith("token "):
                        api_key = hv_s[6:].strip()
                        auth_mode = "token"
                    else:
                        api_key = hv_s
                        auth_mode = "raw"
                elif hk_l == "x-api-key":
                    api_key, auth_mode = hv_s, "x_api_key"
                elif hk_l == "api-key":
                    api_key, auth_mode = hv_s, "api_key"
                elif hk_l == "x-goog-api-key":
                    api_key, auth_mode = hv_s, "x_goog_api_key"
                elif hk_l == "x-key":
                    api_key, auth_mode = hv_s, "x_key"
                elif hk_l == "model" and not model:
                    model = hv_s
                    if auth_mode == "apikey":
                        auth_mode = "pruna_model"
                elif hk_l == "apikey":
                    api_key = hv_s
                    auth_mode = "pruna_model" if model else "apikey"
            continue
        if tok in ("-F", "--form") and i + 1 < len(tokens):
            fval = tokens[i + 1]
            i += 2
            if fval.lower().startswith("model=") and not model:
                model = fval.split("=", 1)[1].strip().strip('"').strip("'")
            continue
        if tok in ("-d", "--data", "--data-raw", "--data-binary") and i + 1 < len(tokens):
            body_str = tokens[i + 1]
            i += 2
            continue
        if tok.startswith(("--data=", "--data-raw=", "--data-binary=")):
            body_str = tok.split("=", 1)[1]
            i += 1
            continue
        if tok.startswith(("http://", "https://")) and not url:
            url = tok
        elif tok in ("--url",) and i + 1 < len(tokens):
            url = tokens[i + 1]
            i += 2
            continue
        elif tok.startswith("--url="):
            url = tok[len("--url="):]
            i += 1
            continue
        i += 1

    if body_str:
        try:
            body_obj = json.loads(body_str)
            if isinstance(body_obj, dict):
                if body_obj.get("model"):
                    model = str(body_obj["model"]).strip()
                if not api_key and body_obj.get("apiKey"):
                    api_key = str(body_obj["apiKey"]).strip()
        except ValueError:
            pass

    # Extract `?key=` into api_key while preserving safe query params like `?api-version=`
    parsed_u = urllib.parse.urlsplit(url)
    kept_q: list[tuple[str, str]] = []
    if parsed_u.query:
        for qk, qv in urllib.parse.parse_qsl(parsed_u.query, keep_blank_values=True):
            if qk.lower() == "key" and qv and not api_key:
                api_key = qv
                auth_mode = "query_key"
            elif qk.lower() in ("api-version", "key"):
                kept_q.append((qk, qv))
    path_u = parsed_u.path or ""
    for leaf in ("/images/edits", "/images/generations", "/chat/completions", "/video/generations", "/videos", "/models"):
        if leaf in path_u:
            path_u = path_u.split(leaf, 1)[0]
            break
    clean_base = urllib.parse.urlunsplit(
        (parsed_u.scheme, parsed_u.netloc, path_u, urllib.parse.urlencode(kept_q), parsed_u.fragment)
    ) if parsed_u.scheme else url

    base_info = sanitize_base_url(clean_base)
    safe_u, url_warn = _validate_imported_url(base_info["url"])
    key_info = sanitize_api_key(api_key)
    proto, eff_auth = _infer_protocol_and_auth(url or safe_u, model, auth_mode)
    warns = base_info["warnings"] + ([url_warn] if url_warn else []) + key_info["warnings"]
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


def _decode_json_param(val: str) -> dict[str, Any] | None:
    if not val:
        return None
    raw = urllib.parse.unquote(val).strip()
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else None
        except ValueError:
            return None
    # Restore spaces erroneously converted from '+' by parse_qs
    padded = raw.replace(" ", "+").replace("-", "+").replace("_", "/")
    rem = len(padded) % 4
    if rem:
        padded += "=" * (4 - rem)
    try:
        decoded = base64.b64decode(padded).decode("utf-8", errors="strict")
        obj = json.loads(decoded)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _extract_from_json_dict(source_type: str, obj: dict[str, Any]) -> dict[str, Any]:
    raw_base = (
        obj.get("baseUrl")
        or obj.get("base_url")
        or obj.get("apiHost")
        or obj.get("api_base")
        or obj.get("url")
        or obj.get("openaiUrl")
        or obj.get("openaiApiHost")
        or ""
    )
    raw_key = (
        obj.get("apiKey")
        or obj.get("api_key")
        or obj.get("key")
        or obj.get("token")
        or obj.get("openaiApiKey")
        or obj.get("openaiKey")
        or ""
    )
    raw_model = obj.get("model") or obj.get("defaultModel") or obj.get("openaiModel") or ""
    if not raw_model and isinstance(obj.get("models"), list) and obj["models"]:
        first_m = obj["models"][0]
        raw_model = first_m.get("id") if isinstance(first_m, dict) else str(first_m)
    base_info = sanitize_base_url(str(raw_base))
    safe_u, url_warn = _validate_imported_url(base_info["url"])
    key_info = sanitize_api_key(str(raw_key))
    proto, auth_mode = _infer_protocol_and_auth(safe_u, str(raw_model))
    warns = base_info["warnings"] + ([url_warn] if url_warn else []) + key_info["warnings"]
    return {
        "source_type": source_type,
        "api_base": safe_u,
        "api_key": key_info["key"],
        "model": str(raw_model).strip(),
        "protocol": proto,
        "auth_mode": auth_mode,
        "exact_url": bool(base_info.get("exact_url")) if safe_u else False,
        "warnings": warns,
    }


def parse_cloud_import_text(raw_text: str) -> dict[str, Any]:
    """Parse pasted config in any of the 5 formats without third-party/WASM parsers."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("请先粘贴 cURL、一键导入链接、JSON 或网址与密钥文本。")

    low = text.lower()

    # 1. cURL command (support `$ curl ...` and `curl.exe ...`)
    if re.match(r"^(?:\$\s+)?curl(?:\.exe)?\s+", text, flags=re.IGNORECASE) or "\ncurl " in low:
        return _parse_curl(text)

    # 2. cherrystudio://providers/api-keys?v=1&data=...
    if low.startswith("cherrystudio://"):
        parsed = urllib.parse.urlsplit(text)
        qs = urllib.parse.parse_qs(parsed.query)
        data_param = (qs.get("data") or [""])[0]
        obj = _decode_json_param(data_param)
        if not obj:
            raise ValueError("无法解析 cherrystudio:// 导入链接中的 data 参数。")
        return _extract_from_json_dict("cherrystudio_deeplink", obj)

    # 3. chatbox:// deep link (supports encoded JSON `config`/`data` or flat query `apiHost`/`openaiKey`)
    if low.startswith("chatbox://"):
        parsed = urllib.parse.urlsplit(text)
        qs = urllib.parse.parse_qs(parsed.query)
        data_param = (qs.get("config") or qs.get("data") or [""])[0]
        obj = _decode_json_param(data_param)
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
    if "settings=" in text:
        frag = text.split("#", 1)[1] if "#" in text else text
        qstr = frag.split("?", 1)[1] if "?" in frag else frag
        qs = urllib.parse.parse_qs(qstr)
        obj = _decode_json_param((qs.get("settings") or [""])[0])
        if obj:
            return _extract_from_json_dict("nextchat_deeplink", obj)

    # 5. Raw JSON object
    if text.startswith("{") and text.endswith("}"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return _extract_from_json_dict("json", obj)
        except ValueError:
            pass

    # 6. `.env` / two-line plain text
    _KNOWN_ENV_KEYS = {
        "OPENAI_BASE_URL", "OPENAI_API_BASE", "API_BASE", "BASE_URL",
        "NAIWA_CLOUD_API_BASE", "NAIWA_VIDEO_API_BASE",
        "OPENAI_API_KEY", "API_KEY", "NAIWA_CLOUD_API_KEY", "NAIWA_VIDEO_API_KEY",
        "OPENAI_MODEL", "MODEL", "NAIWA_CLOUD_MODEL", "NAIWA_VIDEO_MODEL",
    }
    env_map: dict[str, str] = {}
    for line in text.splitlines():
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
            or ""
        )
        raw_key = (
            env_map.get("OPENAI_API_KEY")
            or env_map.get("API_KEY")
            or env_map.get("NAIWA_CLOUD_API_KEY")
            or env_map.get("NAIWA_VIDEO_API_KEY")
            or ""
        )
        raw_model = (
            env_map.get("OPENAI_MODEL")
            or env_map.get("MODEL")
            or env_map.get("NAIWA_CLOUD_MODEL")
            or env_map.get("NAIWA_VIDEO_MODEL")
            or ""
        )
        base_info = sanitize_base_url(raw_base)
        safe_u, url_warn = _validate_imported_url(base_info["url"])
        key_info = sanitize_api_key(raw_key)
        proto, auth_mode = _infer_protocol_and_auth(safe_u, raw_model)
        warns = base_info["warnings"] + ([url_warn] if url_warn else []) + key_info["warnings"]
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

    # Plain two-line / Chinese label snippet (strip backticks & Markdown emphasis/bullets)
    cleaned_lines: list[str] = []
    for ln in text.splitlines():
        s = re.sub(r"^[\s>*\-•]+", "", ln).replace("`", "").replace("**", "").strip()
        if s:
            cleaned_lines.append(s)
    joined_plain = "\n".join(cleaned_lines)
    url_match = _URL_IN_TEXT_RE.search(joined_plain)
    raw_base = url_match.group(0) if url_match else ""
    if not raw_base and re.search(r"(?:javascript|file|data):", joined_plain, flags=re.IGNORECASE):
        bad_m = re.search(r"(?:javascript|file|data):[^\s'\"<>]+", joined_plain, flags=re.IGNORECASE)
        if bad_m:
            raw_base = bad_m.group(0)
    raw_key = ""
    for ln in cleaned_lines:
        if re.search(r"(?:api[\s_-]*key|密钥|令牌|token|secret)\s*[:：]\s*(.+)$", ln, flags=re.IGNORECASE):
            km = re.search(r"(?:api[\s_-]*key|密钥|令牌|token|secret)\s*[:：]\s*(.+)$", ln, flags=re.IGNORECASE)
            if km and km.group(1).strip():
                raw_key = km.group(1).strip()
                break
        if raw_base and raw_base in ln:
            continue
        if re.match(r"^(?:接口地址|地址|base[\s_-]*url|url|endpoint)\s*[:：]", ln, flags=re.IGNORECASE):
            continue
        if not raw_key:
            raw_key = ln
    if not raw_base and not raw_key:
        raise ValueError("未能从粘贴文本中识别出接口地址或密钥。")
    base_info = sanitize_base_url(raw_base)
    safe_u, url_warn = _validate_imported_url(base_info["url"])
    key_info = sanitize_api_key(raw_key)
    proto, auth_mode = _infer_protocol_and_auth(safe_u, "")
    warns = base_info["warnings"] + ([url_warn] if url_warn else []) + key_info["warnings"]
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
