"""Naiwa Studio 出图对照组运行脚本（用于提示词或引擎改动前后对比真实出图效果）。

用法示例：
  # 仅编译提示词并生成清单与深色对照页（不真实出图）
  python tools/visual_regression/run.py --dry-run

  # 使用默认通道真实出图（只跑 1 个用例冒烟）
  python tools/visual_regression/run.py --limit 1

  # 指定通道、画质与部分用例
  python tools/visual_regression/run.py --channel local_qwen --quality turbo --cases 01_naiwa_azure_native,03_naidan_armless_hold_drink

  # 指定输出根目录（默认保存在仓库 _local/visual_regression，不入库）
  python tools/visual_regression/run.py --out E:\\path\\to\\regression_out
"""

from __future__ import annotations

import argparse
import html
import json
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app import APP_VERSION
from app import runtime_paths
from app.backends import CloudRefBackend
from app.fs_utils import atomic_write_text, unlink_file_with_retry
from app.presets_loader import load_presets
from app.prompt_compiler import CompileRequest, compile_generation_tasks
from app.runtime_paths import get_default_data_dir, get_dotenv_candidates
from app.server import _create_local_backend
from app.storage import StudioStorage
from start import load_dotenv

CASES_PATH = Path(__file__).resolve().parent / "cases.json"


def _git_short_head() -> str | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if res.returncode == 0:
            return res.stdout.strip() or None
    except Exception:
        pass
    return None


_TIMESTAMP_RUN_DIR_RE = re.compile(r"^(\d{8}-\d{6})(?:_(\d+))?$")
_RUN_DIR_NAME_RE = re.compile(r"^(.+?)(?:_(\d+))?$")


def _run_dir_sort_key(path: Path) -> tuple[int, str, int, str]:
    name = path.name
    tm = _TIMESTAMP_RUN_DIR_RE.fullmatch(name)
    if tm:
        return (1, tm.group(1), int(tm.group(2) or 0), name)
    m = _RUN_DIR_NAME_RE.fullmatch(name)
    if m and m.group(2) is not None:
        return (0, m.group(1), int(m.group(2)), name)
    return (0, name, 0, name)


def _find_previous_run(out_root: Path, current_dir: Path) -> tuple[Path, dict[str, Any]] | None:
    if not out_root.is_dir():
        return None
    candidates = sorted(
        (
            p
            for p in out_root.iterdir()
            if p.is_dir() and p.resolve() != current_dir.resolve() and (p / "manifest.json").is_file()
        ),
        key=_run_dir_sort_key,
        reverse=True,
    )
    for cand in candidates:
        try:
            data = json.loads((cand / "manifest.json").read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("cases"), list):
                return cand, data
        except Exception:
            continue
    return None


def _render_compare_html(
    manifest: dict[str, Any],
    prev_dir: Path | None,
    prev_manifest: dict[str, Any] | None,
) -> str:
    prev_map: dict[str, dict[str, Any]] = {}
    if prev_manifest:
        for entry in prev_manifest.get("cases") or []:
            if isinstance(entry, dict) and entry.get("id"):
                prev_map[str(entry["id"])] = entry

    prev_label = html.escape(prev_dir.name) if prev_dir else "无上一轮记录"
    rows: list[str] = []
    for entry in manifest["cases"]:
        cid = str(entry["id"])
        prev_entry = prev_map.get(cid)
        cur_items = entry.get("items") or []
        prev_items = (prev_entry.get("items") or []) if prev_entry else []

        cur_inst = "\n---\n".join(str(x.get("instruction") or "") for x in cur_items)
        prev_inst = "\n---\n".join(str(x.get("instruction") or "") for x in prev_items) if prev_entry else ""
        prompt_changed = bool(prev_entry and cur_inst != prev_inst)
        badge_html = (
            '<span class="badge warn">提示词有变化</span>'
            if prompt_changed
            else ('<span class="badge ok">提示词一致</span>' if prev_entry else '<span class="badge muted">首次基准</span>')
        )

        def _render_slot(item_list: list[dict[str, Any]], dir_prefix: str) -> str:
            if not item_list:
                return '<div class="placeholder">无任务</div>'
            blocks: list[str] = []
            for it in item_list:
                fname = it.get("image")
                err = it.get("error")
                if fname:
                    norm_fname = str(fname).replace("\\", "/")
                    quoted_name = urllib.parse.quote(norm_fname, safe="/")
                    src = html.escape(f"{dir_prefix}{quoted_name}")
                    meta = f"{html.escape(str(it.get('label') or ''))} · {html.escape(str(it.get('elapsedSec') or 0))}s"
                    blocks.append(f'<figure><img src="{src}" alt="{html.escape(cid)}" loading="lazy" /><figcaption>{meta}</figcaption></figure>')
                elif err:
                    blocks.append(f'<div class="placeholder err">失败：{html.escape(str(err))}</div>')
                else:
                    blocks.append(f'<div class="placeholder">未出图（{html.escape(str(it.get("label") or ""))}）</div>')
            return "".join(blocks)

        prev_prefix = f"../{urllib.parse.quote(prev_dir.name, safe='')}/" if prev_dir else ""
        prev_html = _render_slot(prev_items, prev_prefix) if prev_dir else '<div class="placeholder">无上一轮</div>'
        cur_html = _render_slot(cur_items, "")

        diff_block = ""
        if prompt_changed:
            diff_block = (
                f"<details open><summary>对比两版提示词</summary>"
                f'<div class="prompt-grid">'
                f"<div><h4>上一轮（{prev_label}）</h4><pre>{html.escape(prev_inst)}</pre></div>"
                f"<div><h4>本轮</h4><pre>{html.escape(cur_inst)}</pre></div>"
                f"</div></details>"
            )
        else:
            diff_block = f"<details><summary>查看提示词</summary><pre>{html.escape(cur_inst)}</pre></details>"

        seed_val = entry.get("seed")
        seed_str = "" if seed_val is None else str(seed_val)
        rows.append(
            f'<section class="case-row">'
            f'<div class="case-head"><div><strong>{html.escape(cid)}</strong> · {html.escape(str(entry.get("desc") or ""))}</div>'
            f'<div class="meta">种子 {html.escape(seed_str)} {badge_html}</div></div>'
            f'<div class="compare-grid"><div class="col"><h3>上一轮（{prev_label}）</h3>{prev_html}</div>'
            f'<div class="col"><h3>本轮</h3>{cur_html}</div></div>'
            f"{diff_block}</section>"
        )

    title = f"Naiwa Studio 出图对照 · {manifest['runId']}"
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>{html.escape(title)}</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{ margin: 0; font-family: -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif; background: #101216; color: #e6e8ec; }}
  header {{ padding: 20px 28px; border-bottom: 1px solid #262a33; background: #161920; position: sticky; top: 0; z-index: 2; }}
  h1 {{ margin: 0 0 6px; font-size: 20px; }}
  .summary {{ font-size: 13px; color: #9ea6b5; }}
  main {{ padding: 20px 28px 40px; max-width: 1400px; margin: 0 auto; display: flex; flex-direction: column; gap: 18px; }}
  .case-row {{ background: #171b22; border: 1px solid #272c36; border-radius: 12px; padding: 16px; }}
  .case-head {{ display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 12px; flex-wrap: wrap; }}
  .meta {{ font-size: 12px; color: #9ea6b5; display: flex; gap: 8px; align-items: center; }}
  .badge {{ padding: 2px 8px; border-radius: 999px; font-size: 12px; border: 1px solid transparent; }}
  .badge.warn {{ background: #3b2610; color: #fbbf24; border-color: #78350f; }}
  .badge.ok {{ background: #102a1f; color: #4ade80; border-color: #166534; }}
  .badge.muted {{ background: #222630; color: #b4bccb; border-color: #353b48; }}
  .compare-grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }}
  .col h3 {{ margin: 0 0 8px; font-size: 13px; color: #9ea6b5; font-weight: 500; }}
  figure {{ margin: 0 0 8px; }}
  img {{ max-width: 100%; border-radius: 8px; border: 1px solid #2e3440; background: #0b0d10; display: block; }}
  figcaption {{ font-size: 12px; color: #9ea6b5; margin-top: 4px; }}
  .placeholder {{ border: 1px dashed #343a47; border-radius: 8px; padding: 28px 16px; text-align: center; color: #8c95a6; background: #12151b; font-size: 13px; }}
  .placeholder.err {{ border-color: #7f1d1d; color: #fca5a5; background: #241315; }}
  details {{ margin-top: 10px; }}
  summary {{ cursor: pointer; font-size: 12px; color: #93c5fd; }}
  .prompt-grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; margin-top: 8px; }}
  h4 {{ margin: 0 0 4px; font-size: 12px; color: #9ea6b5; }}
  pre {{ margin: 0; white-space: pre-wrap; word-break: break-word; background: #0f1217; border: 1px solid #252a34; border-radius: 8px; padding: 10px; font-size: 12px; line-height: 1.5; color: #d5dae3; }}
  @media (max-width: 820px) {{ .compare-grid, .prompt-grid {{ grid-template-columns: 1fr; }} }}
</style>
</head>
<body>
<header>
  <h1>{html.escape(title)}</h1>
  <div class="summary">
    版本 v{html.escape(str(manifest.get("version") or ""))} · 提交 {html.escape(str(manifest.get("gitHead") or "unknown"))} ·
    通道 {html.escape(str(manifest.get("channel") or ""))} · 画质 {html.escape(str(manifest.get("quality") or ""))} ·
    模式 {"仅编译未出图" if manifest.get("dryRun") else "真实出图"} ·
    上一轮：{prev_label}
  </div>
</header>
<main>
  {"".join(rows)}
</main>
</body>
</html>
"""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Naiwa Studio 出图对照组运行脚本")
    parser.add_argument("--channel", choices=["local_qwen", "cloud_ref"], default=None, help="生图通道（默认取当前设置）")
    parser.add_argument("--quality", default="turbo", help="生成画质档位（默认 turbo）")
    parser.add_argument("--cases", default=None, help="仅运行指定用例 ID（逗号分隔）")
    parser.add_argument("--limit", type=int, default=None, help="最多运行前 N 个用例")
    parser.add_argument("--dry-run", action="store_true", help="仅编译提示词并生成清单与对照页，不真实出图")
    parser.add_argument("--out", default=None, help="输出根目录（默认 <仓库>/_local/visual_regression）")
    return parser.parse_args(argv)


_SAFE_CASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,80}$")


def _resolve_state_dir(repo_root: Path = REPO_ROOT) -> Path | None:
    fn = (
        getattr(runtime_paths, "get_app_state_root", None)
        or getattr(runtime_paths, "get_app_state_dir", None)
        or getattr(runtime_paths, "get_state_dir", None)
    )
    if callable(fn):
        try:
            return Path(fn(repo_root)).resolve()
        except TypeError:
            try:
                return Path(fn()).resolve()
            except Exception:
                return None
        except Exception:
            return None
    return None


def _is_link_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if hasattr(path, "is_junction") and path.is_junction():
            return True
    except OSError:
        return True
    return False


def _validate_out_root(out_root: Path) -> Path:
    """Reject tracked repository folders, filesystem roots, and symlink/junction ancestors for --out."""
    abs_p = out_root if out_root.is_absolute() else (Path.cwd() / out_root)
    parts = abs_p.parts
    if not parts:
        raise ValueError(f"非法的输出目录：{out_root}")
    cur = Path(parts[0])
    if _is_link_or_junction(cur):
        raise ValueError(f"输出目录路径包含符号链接或目录联接，已拒绝：{cur}")
    for part in parts[1:]:
        if part == ".":
            continue
        cur = cur.parent if part == ".." else (cur / part)
        if _is_link_or_junction(cur):
            raise ValueError(f"输出目录路径包含符号链接或目录联接，已拒绝：{cur}")

    resolved = abs_p.resolve()
    repo_resolved = REPO_ROOT.resolve()
    local_resolved = (REPO_ROOT / "_local").resolve()
    forbidden = {Path(resolved.anchor).resolve(), repo_resolved}
    if resolved in forbidden or resolved in repo_resolved.parents:
        raise ValueError(f"拒绝写入受保护根目录或仓库根目录：{resolved}")
    if repo_resolved in resolved.parents:
        if not (resolved.is_relative_to(local_resolved) and resolved != local_resolved):
            raise ValueError(f"仓库内输出目录必须位于 _local/ 子目录下，禁止写入受跟踪目录：{resolved}")
    if resolved.exists() and not resolved.is_dir():
        raise ValueError(f"输出路径已存在且不是目录：{resolved}")
    return resolved


def _read_channel_readonly(
    data_dir: Path,
    default_channel: str,
    *,
    state_dir: Path | None = None,
) -> str:
    candidates: list[Path] = []
    eff_state = state_dir if state_dir is not None else _resolve_state_dir(REPO_ROOT)
    if eff_state is not None:
        candidates.append(eff_state / "settings.json")
    candidates.append(data_dir / "settings.json")

    seen: set[Path] = set()
    for settings_file in candidates:
        try:
            key = settings_file.resolve()
        except OSError:
            key = settings_file
        if key in seen or not settings_file.is_file():
            continue
        seen.add(key)
        try:
            raw = json.loads(settings_file.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                ch = str(raw.get("channel") or "").strip()
                if ch in ("local_qwen", "cloud_ref"):
                    return ch
        except Exception:
            continue
    return default_channel


def _allocate_run_dir(out_root: Path) -> tuple[str, Path]:
    out_root.mkdir(parents=True, exist_ok=True)
    base_id = time.strftime("%Y%m%d-%H%M%S")
    suffix = 0
    while True:
        run_id = base_id if suffix == 0 else f"{base_id}_{suffix}"
        run_dir = out_root / run_id
        try:
            run_dir.mkdir(parents=False, exist_ok=False)
            return run_id, run_dir
        except FileExistsError:
            suffix += 1


_OPTIONAL_CASE_STR_FIELDS = (
    "desc",
    "gen_mode",
    "creation_type",
    "scene_text",
    "scene_preset_id",
    "action_preset_id",
    "outfit_preset_id",
    "style_mode",
    "style_id",
    "custom_style_text",
    "style_ref_path",
    "ratio",
)


_OPTIONAL_CASE_BOOL_FIELDS = (
    "force_preset_lighting",
    "auto_yield_light",
)


def _case_str(case: dict[str, Any], key: str, default: str) -> str:
    val = case.get(key)
    return default if val is None else str(val)


def _case_bool(case: dict[str, Any], key: str, default: bool) -> bool:
    val = case.get(key)
    return default if val is None else bool(val)


def _load_cases(cases_path: Path) -> list[dict[str, Any]]:
    try:
        raw = json.loads(cases_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"cases.json JSON 格式错误：{exc}") from exc
    if not isinstance(raw, list) or not raw:
        raise ValueError("cases.json 必须是非空数组")
    seen_ids: set[str] = set()
    seen_ids_lower: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"cases.json[{idx}] 必须是对象")
        cid = item.get("id")
        if not isinstance(cid, str) or not _SAFE_CASE_ID_RE.fullmatch(cid):
            raise ValueError(f"cases.json[{idx}] 包含非法用例 id：{cid!r}")
        cid_low = cid.lower()
        if cid in seen_ids or cid_low in seen_ids_lower:
            raise ValueError(f"cases.json 存在重复用例 id：{cid}")
        seen_ids.add(cid)
        seen_ids_lower.add(cid_low)
        cids = item.get("char_ids")
        if not isinstance(cids, list) or not cids or not all(isinstance(c, str) and c.strip() for c in cids):
            raise ValueError(f"cases.json 用例 {cid} 缺少有效 char_ids")
        if isinstance(item.get("seed"), bool) or not isinstance(item.get("seed"), int):
            raise ValueError(f"cases.json 用例 {cid} 的 seed 必须是整数")
        for field in _OPTIONAL_CASE_STR_FIELDS:
            val = item.get(field)
            if val is not None and not isinstance(val, str):
                raise ValueError(f"cases.json 用例 {cid} 的 {field} 必须是文本或 null")
        for field in _OPTIONAL_CASE_BOOL_FIELDS:
            val = item.get(field)
            if val is not None and not isinstance(val, bool):
                raise ValueError(f"cases.json 用例 {cid} 的 {field} 必须是布尔值或 null")
    return raw


def _safe_print(text: str, *, file: Any = None) -> None:
    stream = sys.stdout if file is None else file
    if stream is None:
        return
    try:
        print(text, file=stream, flush=True)
    except UnicodeEncodeError:
        enc = getattr(stream, "encoding", None) or "ascii"
        safe = text.encode(enc, errors="replace").decode(enc, errors="replace")
        print(safe, file=stream, flush=True)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.limit is not None and args.limit < 0:
        _safe_print(f"错误：--limit 不能为负数（收到 {args.limit}）", file=sys.stderr)
        return 2

    for env_path in get_dotenv_candidates(REPO_ROOT):
        load_dotenv(env_path)

    presets = load_presets(REPO_ROOT)
    quality = str(args.quality or "turbo").strip()
    try:
        presets.get_quality(quality, strict=True)
    except ValueError as exc:
        _safe_print(f"错误：{exc}", file=sys.stderr)
        return 2

    data_dir = get_default_data_dir(REPO_ROOT)
    state_dir = _resolve_state_dir(REPO_ROOT)
    default_channel = str(presets.defaults.get("channel") or "local_qwen")
    storage = None
    settings: dict[str, Any] = {}
    if args.dry_run:
        channel = args.channel or _read_channel_readonly(data_dir, default_channel, state_dir=state_dir)
    else:
        storage = StudioStorage(REPO_ROOT, presets, data_dir=data_dir)
        settings = storage.get_internal_settings()
        channel = args.channel or str(settings.get("channel") or default_channel)

    all_cases = _load_cases(CASES_PATH)
    selected = all_cases
    if args.cases is not None:
        want = {s.strip() for s in args.cases.split(",") if s.strip()}
        if not want:
            _safe_print("错误：--cases 至少需要指定一个有效的用例 ID", file=sys.stderr)
            return 2
        available_ids = {str(c["id"]) for c in all_cases}
        unknown = sorted(want - available_ids)
        if unknown:
            _safe_print(f"错误：未找到指定用例 ID：{', '.join(unknown)}", file=sys.stderr)
            return 2
        selected = [c for c in selected if c["id"] in want]
    if args.limit is not None:
        selected = selected[: args.limit]

    raw_out = Path(args.out) if args.out else (REPO_ROOT / "_local" / "visual_regression")
    try:
        out_root = _validate_out_root(raw_out)
    except ValueError as exc:
        _safe_print(f"错误：{exc}", file=sys.stderr)
        return 2
    run_id, run_dir = _allocate_run_dir(out_root)

    backend = None
    if not args.dry_run:
        assert storage is not None
        if channel == "local_qwen":
            backend = _create_local_backend(
                repo_root=REPO_ROOT,
                data_dir=storage.data_dir,
                settings=settings,
                presets=presets,
                tmp_dir=storage.tmp_dir,
            )
        elif channel == "cloud_ref":
            eff_state = getattr(storage, "state_dir", None) or state_dir
            backend = CloudRefBackend(
                settings,
                tmp_dir=storage.tmp_dir,
                data_dir=storage.data_dir,
                state_dir=eff_state,
            )
        else:
            raise ValueError(f"不支持的生图通道：{channel}")

    results: list[dict[str, Any]] = []
    for c_idx, case in enumerate(selected, start=1):
        cid = str(case["id"])
        seed = int(case["seed"])
        _safe_print(f"[{c_idx}/{len(selected)}] {cid} ({case.get('desc', '')})")
        entry: dict[str, Any] = {
            "id": cid,
            "desc": str(case.get("desc") or ""),
            "seed": seed,
            "items": [],
        }
        try:
            raw_ref = case.get("style_ref_path")
            ref_path: Path | None = None
            if isinstance(raw_ref, str) and raw_ref.strip():
                rp = Path(raw_ref.strip())
                ref_path = rp if rp.is_absolute() else (REPO_ROOT / rp)
            req = CompileRequest(
                char_ids=list(case["char_ids"]),
                gen_mode=_case_str(case, "gen_mode", "single"),
                creation_type=_case_str(case, "creation_type", "scene"),
                scene_text=_case_str(case, "scene_text", ""),
                scene_preset_id=_case_str(case, "scene_preset_id", "free"),
                action_preset_id=_case_str(case, "action_preset_id", "none"),
                outfit_preset_id=_case_str(case, "outfit_preset_id", "none"),
                style_mode=_case_str(case, "style_mode", "world"),
                style_id=case.get("style_id"),
                custom_style_text=_case_str(case, "custom_style_text", ""),
                style_ref_path=ref_path,
                ratio=_case_str(case, "ratio", "3:4"),
                force_preset_lighting=_case_bool(case, "force_preset_lighting", False),
                auto_yield_light=_case_bool(case, "auto_yield_light", True),
                quality=quality,
            )
            tasks = compile_generation_tasks(req, presets)
        except Exception as exc:
            entry["items"].append({"label": "编译失败", "instruction": "", "image": None, "elapsedSec": 0.0, "error": str(exc)})
            results.append(entry)
            _safe_print(f"  编译失败: {exc}")
            continue

        for t_idx, task in enumerate(tasks):
            item: dict[str, Any] = {
                "label": task.label,
                "referenceStrategy": task.reference_strategy,
                "instruction": task.instruction,
                "image": None,
                "elapsedSec": 0.0,
                "error": None,
            }
            if not args.dry_run and backend is not None:
                fname = f"{cid}_{t_idx}.png"
                out_path = run_dir / fname
                t0 = time.monotonic()
                try:
                    def _prog(cur: int, tot: int, text: str) -> None:
                        _safe_print(f"    [{cur}/{tot}] {text}")

                    res = backend.generate_image(
                        task=task,
                        output_path=out_path,
                        quality=quality,
                        seed=seed,
                        progress_cb=_prog,
                        cancel_event=threading.Event(),
                    )
                    item["image"] = fname
                    item["elapsedSec"] = round(float(res.elapsed_sec or (time.monotonic() - t0)), 1)
                    _safe_print(f"  完成 -> {out_path.name} ({item['elapsedSec']}s)")
                except Exception as exc:
                    unlink_file_with_retry(out_path, retries=4, base_delay=0.02, missing_ok=True, ignore_errors=True)
                    item["error"] = str(exc)
                    item["elapsedSec"] = round(time.monotonic() - t0, 1)
                    _safe_print(f"  出图失败: {exc}")
            entry["items"].append(item)
        results.append(entry)

    manifest: dict[str, Any] = {
        "runId": run_id,
        "version": APP_VERSION,
        "gitHead": _git_short_head(),
        "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "channel": channel,
        "quality": quality,
        "dryRun": bool(args.dry_run),
        "cases": results,
    }
    atomic_write_text(
        run_dir / "manifest.json",
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    prev = _find_previous_run(out_root, run_dir)
    prev_dir, prev_manifest = prev if prev else (None, None)
    html_text = _render_compare_html(manifest, prev_dir, prev_manifest)
    html_path = run_dir / "index.html"
    atomic_write_text(html_path, html_text, encoding="utf-8")
    _safe_print(f"已生成清单与对照页：{html_path}")
    has_errors = any(it.get("error") for entry in results for it in entry.get("items") or [])
    return 1 if has_errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
