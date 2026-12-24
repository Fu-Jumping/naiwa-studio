"""Real multi-reference image generation backends for Naiwa Studio V2.

Supports three production channels:
1. `local_qwen`: Local Qwen-Image-2.1 via `qil.exe edit` with Blank-Canvas-First support,
   live subprocess step parsing, `--keep-engine`, and clean cancellation.
2. `cloud_ref`: Cloud multi-image edit API (OpenAI `/images/edits` multipart upload) with
   zero API key leakage.
3. `demo`: Fast offline Pillow-composited preview generator respecting exact aspect ratios,
   character sheets, style boards, multi-character groups, and seed variations.
"""

from __future__ import annotations

import base64
import io
import os
import random
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import requests
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

from app.presets_loader import PresetBundle
from app.prompt_compiler import CompiledTask
from app.setup_manager import find_qil_executable

ProgressCallback = Callable[[int, int, str], None]

STEP_RE = re.compile(r"(?:(?:step|steps|采样|进度)\s*[:：]?\s*(\d+)\s*/\s*(\d+)|(\d+)\s*/\s*(\d+)\s*\[[^\]]*(?:it/s|s/it))", re.IGNORECASE)
PCT_RE = re.compile(r"(\d{1,3})\s*%\s*\|")


@dataclass
class GenerationResult:
    output_path: Path
    seed: int
    width: int
    height: int
    elapsed_sec: float
    channel_used: str
    reference_strategy: str


def _create_blank_canvas(tmp_dir: Path, size: tuple[int, int], color: tuple[int, int, int]) -> Path:
    tmp_dir.mkdir(parents=True, exist_ok=True)
    canvas_path = tmp_dir / f"canvas_{size[0]}x{size[1]}_{uuid.uuid4().hex[:8]}.png"
    Image.new("RGB", size, color).save(canvas_path, "PNG")
    return canvas_path


def _prepare_scaled_ref(tmp_dir: Path, src_path: Path, max_long_edge: int) -> Path | None:
    """Downscale auxiliary reference images for 8 GB VRAM stability without touching <image1> canvas."""
    with Image.open(src_path) as raw:
        w, h = raw.size
        if max(w, h) <= max_long_edge:
            return None
        im = raw.convert("RGB")
        im.thumbnail((max_long_edge, max_long_edge), Image.Resampling.LANCZOS)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        out = tmp_dir / f"ref_opt_{uuid.uuid4().hex[:8]}.png"
        im.save(out, "PNG")
        return out


def _extract_front_sprite(sheet_path: Path) -> Image.Image:
    """Extract left front character with white background made transparent (for fast demo previews)."""
    with Image.open(sheet_path) as raw:
        im = raw.convert("RGBA")
    w, h = im.size
    crop = im.crop((0, 0, max(1, int(w * 0.365)), h))
    r, g, b, a = crop.split()
    # Mask pixels where R, G, and B are all > 242 as transparent (C-speed Pillow, zero DeprecationWarning)
    rm = r.point(lambda v: 0 if v > 242 else 255)
    gm = g.point(lambda v: 0 if v > 242 else 255)
    bm = b.point(lambda v: 0 if v > 242 else 255)
    from PIL import ImageChops
    fg_mask = ImageChops.lighter(ImageChops.lighter(rm, gm), bm)
    new_alpha = ImageChops.darker(a, fg_mask)
    crop.putalpha(new_alpha)
    bbox = crop.getbbox()
    return crop.crop(bbox) if bbox else crop


class LocalQwenBackend:
    """Calls local `qil.exe edit` (Qwen-Image-2.1) with real multi-image references and step streaming."""

    def __init__(self, settings: dict[str, Any], tmp_dir: Path) -> None:
        self.settings = settings
        self.tmp_dir = tmp_dir

    def _require_qil(self) -> Path:
        qil = find_qil_executable(self.settings.get("local_qil_path"))
        if not qil:
            raise RuntimeError(
                "未在本机检测到本地千问生图程序（qil.exe）。请在「设置 → 生图引擎」指定程序路径，或切换至「云端接口 / 演示模式」。"
            )
        return qil

    def generate_image(
        self,
        task: CompiledTask,
        output_path: Path,
        quality: str = "turbo",
        seed: int | None = None,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> GenerationResult:
        qil = self._require_qil()
        use_seed = seed if seed is not None else random.randint(100000, 999999999)
        qil_preset = "draft" if quality == "turbo" else "standard"
        t0 = time.time()

        tmp_files: list[Path] = []
        image_inputs: list[Path] = []
        try:
            if task.reference_strategy == "direct_style_embed":
                raw_inputs = list(task.reference_images)
            else:
                tmp_canvas = _create_blank_canvas(self.tmp_dir, task.canvas_size, task.canvas_color)
                tmp_files.append(tmp_canvas)
                raw_inputs = [tmp_canvas, *task.reference_images]

            # Keep <image1> at exact target output size; cap auxiliary reference images (index >= 1)
            # so 8 GB VRAM GPUs never spill into shared RAM paging on 3+ reference calls.
            n_imgs = len(raw_inputs)
            aux_cap = 640 if n_imgs >= 4 else (768 if n_imgs == 3 else 896)
            for idx, img_p in enumerate(raw_inputs):
                if idx == 0:
                    image_inputs.append(img_p)
                else:
                    scaled = _prepare_scaled_ref(self.tmp_dir, img_p, aux_cap)
                    if scaled is not None:
                        tmp_files.append(scaled)
                        image_inputs.append(scaled)
                    else:
                        image_inputs.append(img_p)

            output_path.parent.mkdir(parents=True, exist_ok=True)
            cmd = [str(qil), "edit", task.instruction]
            for img_p in image_inputs:
                cmd.extend(["-i", str(img_p)])
            cmd.extend(["--preset", qil_preset, "--seed", str(use_seed), "--out", str(output_path), "--keep-engine"])

            if progress_cb:
                progress_cb(0, 20, "正在唤醒本地千问引擎并装载参考图…")

            env = dict(os.environ)
            env["PYTHONUNBUFFERED"] = "1"
            last_tail = ""
            for attempt in range(2):
                if cancel_event and cancel_event.is_set():
                    raise InterruptedError("已取消当前本地生图任务")

                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=env,
                )

                stop_helpers = threading.Event()
                seen_explicit_step = threading.Event()
                prog_lock = threading.Lock()
                max_reported_ratio = [0.0]

                def _emit_progress(cur: int, tot: int, text: str, force: bool = False) -> None:
                    if progress_cb is None:
                        return
                    tot_safe = max(1, tot)
                    ratio = min(1.0, max(0.0, cur / tot_safe))
                    with prog_lock:
                        if not force and stop_helpers.is_set():
                            return
                        if not force and ratio < max_reported_ratio[0]:
                            cur = int(round(max_reported_ratio[0] * tot_safe))
                        else:
                            max_reported_ratio[0] = ratio
                        progress_cb(cur, tot_safe, text)

                def _terminate_proc() -> None:
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            proc.kill()

                watch_thread: threading.Thread | None = None
                if cancel_event is not None:
                    def _watch_cancel() -> None:
                        while not stop_helpers.is_set():
                            if cancel_event.wait(timeout=0.2):
                                _terminate_proc()
                                return
                    watch_thread = threading.Thread(target=_watch_cancel, daemon=True)
                    watch_thread.start()

                hb_thread: threading.Thread | None = None
                if progress_cb is not None:
                    est_total_sec = 95.0 if quality == "turbo" else 170.0
                    if n_imgs >= 3:
                        est_total_sec *= 1.35

                    def _heartbeat() -> None:
                        while not stop_helpers.wait(timeout=1.5):
                            if proc.poll() is not None or seen_explicit_step.is_set():
                                continue
                            elapsed = max(1, int(time.time() - t0))
                            est_step = min(18, max(1, int(18 * (1.0 - 1.0 / (1.0 + elapsed / (est_total_sec * 0.45))))))
                            phase = "正在装载模型与参考图" if elapsed < 12 else "本地千问正在渲染画面"
                            _emit_progress(est_step, 20, f"{phase}（已耗时 {elapsed} 秒）…")

                    hb_thread = threading.Thread(target=_heartbeat, daemon=True)
                    hb_thread.start()

                collected_logs: list[str] = []
                assert proc.stdout is not None
                try:
                    buf = ""
                    while True:
                        ch = proc.stdout.read(1)
                        if not ch:
                            break
                        if cancel_event and cancel_event.is_set():
                            break
                        if ch in ("\n", "\r"):
                            text_line = buf.strip()
                            buf = ""
                            if text_line:
                                collected_logs.append(text_line)
                                m_step = STEP_RE.search(text_line)
                                m_pct = PCT_RE.search(text_line)
                                if m_step:
                                    g1 = m_step.group(1) or m_step.group(3)
                                    g2 = m_step.group(2) or m_step.group(4)
                                    cur, tot = int(g1), max(1, int(g2))
                                    if cur <= tot and 2 <= tot <= 100:
                                        seen_explicit_step.set()
                                        _emit_progress(cur, tot, f"本地千问正在渲染（第 {cur}/{tot} 步）…")
                                elif m_pct:
                                    pct = min(99, int(m_pct.group(1)))
                                    seen_explicit_step.set()
                                    _emit_progress(pct, 100, f"本地千问正在渲染（{pct}%）…")
                        else:
                            buf += ch
                    if buf.strip():
                        collected_logs.append(buf.strip())
                finally:
                    stop_helpers.set()
                    if cancel_event and cancel_event.is_set():
                        _terminate_proc()
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
                    if hb_thread is not None:
                        hb_thread.join(timeout=1.0)
                    if watch_thread is not None:
                        watch_thread.join(timeout=1.0)

                try:
                    rc = proc.wait(timeout=30 if (cancel_event and cancel_event.is_set()) else 900)
                except subprocess.TimeoutExpired:
                    _terminate_proc()
                    raise RuntimeError("本地千问生图超时，已中止当前进程")
                if cancel_event and cancel_event.is_set():
                    raise InterruptedError("已取消当前本地生图任务")

                if rc == 0 and output_path.is_file():
                    break
                last_tail = " | ".join(collected_logs[-3:]) if collected_logs else f"exit={rc}"
                is_transient_cold_start = attempt == 0 and (
                    "hostbuf_file_reader_read" in last_tail or "starting engine" in last_tail.lower()
                )
                if is_transient_cold_start:
                    if progress_cb:
                        progress_cb(1, 20, "本地引擎冷启动重试中…")
                    time.sleep(2.0)
                    continue
                raise RuntimeError(f"本地千问出图失败：{last_tail}")

            if not output_path.is_file():
                raise RuntimeError(f"本地千问出图失败：{last_tail}")

            with Image.open(output_path) as out_im:
                w, h = out_im.size

            if progress_cb:
                progress_cb(20, 20, "渲染完成")

            return GenerationResult(
                output_path=output_path,
                seed=use_seed,
                width=w,
                height=h,
                elapsed_sec=round(time.time() - t0, 1),
                channel_used="local_qwen",
                reference_strategy=task.reference_strategy,
            )
        finally:
            for tf in tmp_files:
                if tf.exists():
                    try:
                        tf.unlink()
                    except OSError:
                        pass

    def generate_custom_sheet(
        self,
        base_sheet_path: Path,
        prompt: str,
        output_path: Path,
        seed: int | None = None,
    ) -> Path:
        qil = self._require_qil()
        use_seed = seed if seed is not None else random.randint(100000, 999999999)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(qil), "edit", prompt,
            "-i", str(base_sheet_path),
            "--preset", "draft",
            "--seed", str(use_seed),
            "--out", str(output_path),
            "--keep-engine",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
        if res.returncode != 0 or not output_path.is_file():
            raise RuntimeError(f"本地自创角色三视图生成失败：{(res.stderr or res.stdout).strip()[:200]}")
        return output_path


class CloudRefBackend:
    """OpenAI-compatible multi-reference image edit backend (`/images/edits`)."""

    def __init__(self, settings: dict[str, Any], tmp_dir: Path | None = None) -> None:
        self.api_base = (settings.get("cloud_api_base") or os.environ.get("NAIWA_CLOUD_API_BASE") or "").strip().rstrip("/")
        self.api_key = (settings.get("cloud_api_key") or os.environ.get("NAIWA_CLOUD_API_KEY") or "").strip()
        self.model = (settings.get("cloud_model") or os.environ.get("NAIWA_CLOUD_MODEL") or "gpt-image-1").strip()
        self.tmp_dir = tmp_dir

    def _safe_error(self, msg: str) -> str:
        if self.api_key and self.api_key in msg:
            msg = msg.replace(self.api_key, "***")
        return msg

    def generate_image(
        self,
        task: CompiledTask,
        output_path: Path,
        quality: str = "turbo",
        seed: int | None = None,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> GenerationResult:
        if not self.api_base or not self.api_key:
            raise RuntimeError("云端接口尚未填写基础地址或访问密钥（API Key），请先在「设置 → 生图引擎」中配置。")

        import mimetypes

        t0 = time.time()
        use_seed = seed if seed is not None else random.randint(100000, 999999999)
        if progress_cb:
            progress_cb(20, 100, "正在上传参考图并请求云端生图接口…")

        w, h = task.canvas_size
        size_str = "1024x1024" if w == h else ("1024x1536" if h > w else "1536x1024")
        url = f"{self.api_base}/images/edits"
        headers = {"Authorization": f"Bearer {self.api_key}"}

        tmp_canvas: Path | None = None
        image_inputs: list[Path] = []
        opened_files = []
        try:
            if task.reference_strategy == "direct_style_embed":
                image_inputs = list(task.reference_images)
            else:
                canvas_dir = self.tmp_dir or output_path.parent
                tmp_canvas = _create_blank_canvas(canvas_dir, task.canvas_size, task.canvas_color)
                image_inputs = [tmp_canvas, *task.reference_images]

            multipart_files = []
            for img_p in image_inputs:
                fh = open(img_p, "rb")
                opened_files.append(fh)
                field_name = "image[]" if len(image_inputs) > 1 else "image"
                mime = mimetypes.guess_type(img_p.name)[0] or "image/png"
                multipart_files.append((field_name, (img_p.name, fh, mime)))

            data = {
                "model": self.model,
                "prompt": task.instruction,
                "size": size_str,
                "n": "1",
            }
            resp = requests.post(url, headers=headers, data=data, files=multipart_files, timeout=180)
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("已取消云端生图任务")

            if resp.status_code >= 400:
                raise RuntimeError(self._safe_error(f"云端接口返回 HTTP {resp.status_code}：{resp.text[:240]}"))

            body = resp.json()
            first = (body.get("data") or [{}])[0]
            if progress_cb:
                progress_cb(85, 100, "正在保存云端返回成图…")

            output_path.parent.mkdir(parents=True, exist_ok=True)
            if first.get("b64_json"):
                raw = base64.b64decode(first["b64_json"])
                with Image.open(io.BytesIO(raw)) as im:
                    im.convert("RGB").save(output_path, "PNG")
            elif first.get("url"):
                import urllib.parse
                parsed_img = urllib.parse.urlparse(str(first["url"]))
                if parsed_img.scheme not in ("https", "http"):
                    raise RuntimeError("云端接口返回的图片地址协议不合法。")
                img_resp = requests.get(first["url"], timeout=60, allow_redirects=False)
                img_resp.raise_for_status()
                with Image.open(io.BytesIO(img_resp.content)) as im:
                    im.convert("RGB").save(output_path, "PNG")
            else:
                raise RuntimeError("云端接口响应中缺少图片数据（b64_json / url）。")

            with Image.open(output_path) as final_im:
                fw, fh_px = final_im.size

            if progress_cb:
                progress_cb(100, 100, "云端渲染完成")

            return GenerationResult(
                output_path=output_path,
                seed=use_seed,
                width=fw,
                height=fh_px,
                elapsed_sec=round(time.time() - t0, 1),
                channel_used="cloud_ref",
                reference_strategy=task.reference_strategy,
            )
        except requests.RequestException as exc:
            raise RuntimeError(self._safe_error(f"连接云端生图接口失败：{exc}")) from exc
        finally:
            for fh in opened_files:
                try:
                    fh.close()
                except OSError:
                    pass
            if tmp_canvas and tmp_canvas.exists():
                try:
                    tmp_canvas.unlink()
                except OSError:
                    pass


class DemoBackend:
    """Fast zero-dependency Pillow preview synthesizer for offline testing & GPU-less demos."""

    def __init__(self, presets: PresetBundle) -> None:
        self.presets = presets

    def generate_image(
        self,
        task: CompiledTask,
        output_path: Path,
        quality: str = "turbo",
        seed: int | None = None,
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> GenerationResult:
        t0 = time.time()
        use_seed = seed if seed is not None else random.randint(100000, 999999999)
        rng = random.Random(use_seed)
        w, h = task.canvas_size

        if progress_cb:
            progress_cb(1, 3, "演示模式：准备目标画幅与角色参考图…")
        time.sleep(0.12)
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("已取消生成")

        # Build background
        if task.reference_strategy == "solid_white_canvas":
            bg = Image.new("RGB", (w, h), (255, 255, 255))
            char_paths = task.reference_images[: len(task.target_char_ids)]
        elif task.reference_strategy == "direct_style_embed":
            style_path = task.reference_images[0]
            char_paths = task.reference_images[1:]
            bg = self._fit_bg(style_path, (w, h), rng)
        elif task.reference_strategy == "blank_canvas_first" and len(task.reference_images) >= 2:
            style_path = task.reference_images[-1]
            char_paths = task.reference_images[:-1]
            bg = self._fit_bg(style_path, (w, h), rng).filter(ImageFilter.GaussianBlur(radius=3))
        else:
            # Custom gradient backdrop
            bg = self._make_gradient((w, h), rng)
            char_paths = task.reference_images

        if progress_cb:
            progress_cb(2, 3, "演示模式：合成角色与风格氛围…")
        time.sleep(0.12)
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("已取消生成")

        canvas = bg.convert("RGBA")
        char_paths = char_paths[:4]
        n_chars = max(1, len(char_paths))
        target_h = int(h * (0.58 if n_chars == 1 else 0.44))
        total_w = 0
        sprites: list[Image.Image] = []
        for cp in char_paths[:4]:
            sp = _extract_front_sprite(cp)
            scale = target_h / max(1, sp.height)
            new_w = max(32, int(sp.width * scale))
            new_h = max(32, int(sp.height * scale))
            if new_w > int(w * (0.78 / n_chars)):
                cap_scale = (w * (0.78 / n_chars)) / new_w
                new_w = max(32, int(new_w * cap_scale))
                new_h = max(32, int(new_h * cap_scale))
            sp_resized = sp.resize((new_w, new_h), Image.Resampling.LANCZOS)
            if rng.random() > 0.55 and n_chars == 1:
                sp_resized = sp_resized.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
            sprites.append(sp_resized)
            total_w += new_w

        gap = int(w * 0.03)
        start_x = (w - (total_w + gap * (len(sprites) - 1))) // 2 + rng.randint(-int(w * 0.04), int(w * 0.04))
        base_y = int(h * 0.86)

        cur_x = max(12, start_x)
        for sp in sprites:
            px = cur_x
            py = max(12, base_y - sp.height)
            # Soft contact shadow
            shadow = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
            sdraw = ImageDraw.Draw(shadow)
            sdraw.ellipse(
                [px + int(sp.width * 0.12), py + sp.height - 14, px + int(sp.width * 0.88), py + sp.height + 12],
                fill=(15, 20, 30, 58),
            )
            shadow = shadow.filter(ImageFilter.GaussianBlur(radius=9))
            canvas = Image.alpha_composite(canvas, shadow)
            canvas.alpha_composite(sp, (px, py))
            cur_x += sp.width + gap

        output_path.parent.mkdir(parents=True, exist_ok=True)
        canvas.convert("RGB").save(output_path, "PNG")

        if progress_cb:
            progress_cb(3, 3, "演示预览完成")

        return GenerationResult(
            output_path=output_path,
            seed=use_seed,
            width=w,
            height=h,
            elapsed_sec=round(time.time() - t0, 1),
            channel_used="demo",
            reference_strategy=task.reference_strategy,
        )

    def _fit_bg(self, path: Path, size: tuple[int, int], rng: random.Random) -> Image.Image:
        w, h = size
        with Image.open(path) as raw:
            im = raw.convert("RGB")
        # Slight random crop/brightness shift per seed so 2/4 batch variations visibly differ
        src_w, src_h = im.size
        target_ratio = w / h
        src_ratio = src_w / src_h
        if src_ratio > target_ratio:
            new_w = int(src_h * target_ratio)
            max_dx = max(0, src_w - new_w)
            dx = rng.randint(0, max_dx) if max_dx > 0 else 0
            im = im.crop((dx, 0, dx + new_w, src_h))
        else:
            new_h = int(src_w / target_ratio)
            max_dy = max(0, src_h - new_h)
            dy = rng.randint(0, max_dy) if max_dy > 0 else 0
            im = im.crop((0, dy, src_w, dy + new_h))
        im = im.resize((w, h), Image.Resampling.LANCZOS)
        im = ImageEnhance.Brightness(im).enhance(rng.uniform(0.92, 1.08))
        return im

    def _make_gradient(self, size: tuple[int, int], rng: random.Random) -> Image.Image:
        w, h = size
        palettes = [
            ((232, 239, 250), (249, 236, 214)),
            ((26, 36, 56), (72, 54, 88)),
            ((224, 240, 232), (244, 232, 210)),
            ((240, 228, 242), (218, 234, 248)),
        ]
        c1, c2 = rng.choice(palettes)
        img = Image.new("RGB", (w, h), c1)
        draw = ImageDraw.Draw(img)
        for y in range(h):
            t = y / max(1, h - 1)
            col = tuple(int(c1[i] * (1 - t) + c2[i] * t) for i in range(3))
            draw.line([(0, y), (w, y)], fill=col)
        return img
