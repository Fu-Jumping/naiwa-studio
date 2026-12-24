"""Naiwa Studio V2 HTTP Server & Streaming Multi-Image Job Manager."""

from __future__ import annotations

import base64
import binascii
import copy
import json
import mimetypes
import queue
import threading
import time
import urllib.parse
import uuid
from email.parser import BytesParser
from email.policy import default as email_default_policy
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from app.backends import CloudRefBackend, DemoBackend, LocalQwenBackend
from app.presets_loader import PresetBundle, load_presets
from app.prompt_compiler import CompileRequest, compile_generation_tasks, enhance_scene_prompt
from app.setup_manager import inspect_environment
from app.storage import StudioStorage


class JobManager:
    """Single-worker generation queue with streaming per-image arrival & step progress."""

    def __init__(self, presets: PresetBundle, storage: StudioStorage, gpu_lock: threading.Lock) -> None:
        self.presets = presets
        self.storage = storage
        self.gpu_lock = gpu_lock
        self._queue: queue.Queue[str] = queue.Queue()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._cancels: dict[str, threading.Event] = {}
        self._lock = threading.RLock()
        self._worker = threading.Thread(target=self._run_loop, name="naiwa-gen-worker", daemon=True)
        self._worker.start()

    def submit_generation(self, payload: dict[str, Any]) -> dict[str, Any]:
        settings = self.storage.get_internal_settings()
        custom_chars = self.storage.list_custom_characters()

        channel = str(payload.get("channel") or settings.get("channel") or "demo")
        quality = str(payload.get("quality") or settings.get("quality") or "turbo")
        gen_mode = str(payload.get("genMode") or "single")
        if gen_mode not in ("single", "batch", "group"):
            gen_mode = "single"
        gen_count = int(payload.get("genCount") or 1)
        if gen_count not in (1, 2, 4):
            gen_count = max(1, min(4, gen_count))

        char_ids = [str(c) for c in (payload.get("charIds") or [self.presets.defaults["char_id"]])]
        style_mode = str(payload.get("styleMode") or "world")
        style_id = str(payload.get("worldId") or self.presets.defaults["style_id"])
        custom_style_text = str(payload.get("customStyleText") or "")
        style_ref_url = str(payload.get("styleRefUrl") or "")
        style_ref_path = self.storage.resolve_media_url(style_ref_url) if style_ref_url else None
        ratio = str(payload.get("ratio") or self.presets.defaults["ratio"])
        scene_text = str(payload.get("scene") or "")
        solid_bg = bool(payload.get("solidBg", False))
        force_solid_bg = bool(payload.get("forceSolidBg", False))
        force_preset_lighting = bool(payload.get("forcePresetLighting", False))
        reroll_work_id = str(payload.get("rerollWorkId") or "").strip() or None

        req = CompileRequest(
            char_ids=char_ids,
            gen_mode=("group" if (reroll_work_id and gen_mode == "group" and len(char_ids) >= 2) else ("single" if reroll_work_id else gen_mode)),
            scene_text=scene_text,
            scene_preset_id=str(payload.get("scenePresetId") or "free"),
            style_mode=style_mode,
            style_id=style_id,
            custom_style_text=custom_style_text,
            style_ref_path=style_ref_path,
            ratio=ratio,
            solid_bg=solid_bg,
            force_solid_bg=force_solid_bg,
            force_preset_lighting=force_preset_lighting,
            auto_yield_bg=bool(settings.get("auto_yield_bg", True)),
            auto_yield_light=bool(settings.get("auto_yield_light", True)),
            quality=quality,
        )
        tasks = compile_generation_tasks(
            req,
            self.presets,
            custom_chars,
            media_resolver=self.storage.resolve_media_url,
        )

        # Handle replace queue mode BEFORE creating the new run so we never race or leave orphans
        if settings.get("queue_mode") == "replace":
            self.cancel_all_pending()

        # Build atomic unit list (each task × gen_count, or 1 if single-card reroll)
        units: list[dict[str, Any]] = []
        actual_count = 1 if reroll_work_id else gen_count
        for task in tasks:
            for k in range(actual_count):
                lbl = (
                    f"{task.label} · #{k + 1}"
                    if (gen_mode == "batch" and actual_count > 1)
                    else (f"方案 #{k + 1}" if (gen_mode != "batch" and actual_count > 1) else task.label)
                )
                units.append({"task": task, "label": lbl, "variation_idx": k})

        total_count = len(units)
        conflicts: list[dict[str, str]] = []
        seen_c: set[str] = set()
        for t in tasks:
            for c in t.conflicts_resolved:
                if c["type"] not in seen_c:
                    seen_c.add(c["type"])
                    conflicts.append(c)

        session_id = payload.get("sessionId")
        run_id = None
        active_run_idx = None
        if not reroll_work_id:
            kind = "batch" if (gen_mode == "batch" and len(tasks) >= 2) else ("multi" if total_count > 1 else "single")
            keep_versions = bool(settings.get("keep_versions", True))
            session_id, run_id, active_run_idx = self.storage.begin_run_in_session(
                session_id,
                {
                    "charIds": char_ids,
                    "genMode": gen_mode,
                    "genCount": gen_count,
                    "styleMode": style_mode,
                    "worldId": style_id,
                    "customStyleText": custom_style_text,
                    "styleRefUrl": style_ref_url,
                    "ratio": ratio,
                    "scenePresetId": payload.get("scenePresetId", "free"),
                    "scene": scene_text,
                    "kind": kind,
                },
                keep_versions=keep_versions,
            )

        job_id = f"job_{uuid.uuid4().hex[:12]}"
        cancel_ev = threading.Event()
        job = {
            "id": job_id,
            "status": "queued",
            "channel": channel,
            "quality": quality,
            "sessionId": session_id,
            "runId": run_id,
            "activeRunIndex": active_run_idx,
            "rerollWorkId": reroll_work_id,
            "totalCount": total_count,
            "completedCount": 0,
            "currentIndex": 0,
            "stepCurrent": 0,
            "stepTotal": 20,
            "stageText": f"已加入队列（共 {total_count} 张）…",
            "items": [],
            "conflictsResolved": conflicts,
            "referenceStrategy": tasks[0].reference_strategy if tasks else "blank_canvas_first",
            "error": None,
            "createdAt": time.time(),
            "_units": units,
        }
        with self._lock:
            self._jobs[job_id] = job
            self._cancels[job_id] = cancel_ev
        self._queue.put(job_id)
        return self._public_job(job)

    def _public_job(self, job: dict[str, Any]) -> dict[str, Any]:
        return copy.deepcopy({k: v for k, v in job.items() if not k.startswith("_")})

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            j = self._jobs.get(job_id)
            return self._public_job(j) if j else None

    def cancel_job(self, job_id: str) -> bool:
        discard_target: tuple[str | None, str | None] | None = None
        with self._lock:
            ev = self._cancels.get(job_id)
            job = self._jobs.get(job_id)
            if not ev or not job:
                return False
            ev.set()
            if job["status"] == "queued":
                job["status"] = "cancelled"
                job["stageText"] = "已取消"
                if not job["items"] and not job["rerollWorkId"]:
                    discard_target = (job["sessionId"], job["runId"])
        if discard_target:
            self.storage.discard_empty_run(*discard_target)
        return True

    def cancel_all_pending(self) -> None:
        to_cancel: list[str] = []
        with self._lock:
            for jid, job in self._jobs.items():
                if job["status"] in ("queued", "running"):
                    to_cancel.append(jid)
        for jid in to_cancel:
            self.cancel_job(jid)

    def _make_backend(self, channel: str) -> Any:
        settings = self.storage.get_internal_settings()
        if channel == "local_qwen":
            return LocalQwenBackend(settings, self.storage.tmp_dir)
        if channel == "cloud_ref":
            return CloudRefBackend(settings, tmp_dir=self.storage.tmp_dir)
        return DemoBackend(self.presets)

    def _run_loop(self) -> None:
        while True:
            job_id = self._queue.get()
            try:
                self._execute_job(job_id)
            except Exception as exc:  # Defensive catch so worker thread never dies
                discard_target = None
                with self._lock:
                    j = self._jobs.get(job_id)
                    if j and j["status"] not in ("cancelled", "completed"):
                        j["status"] = "failed"
                        j["error"] = str(exc)
                        j["stageText"] = f"生成失败：{exc}"
                        if not j["items"] and not j["rerollWorkId"]:
                            discard_target = (j["sessionId"], j["runId"])
                if discard_target:
                    self.storage.discard_empty_run(*discard_target)
            finally:
                self._queue.task_done()

    def _execute_job(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            cancel_ev = self._cancels.get(job_id)
            if not job or not cancel_ev or cancel_ev.is_set():
                if job:
                    job["status"] = "cancelled"
                    if not job["items"] and not job["rerollWorkId"]:
                        self.storage.discard_empty_run(job["sessionId"], job["runId"])
                return
            job["status"] = "running"
            units = list(job["_units"])
            channel = job["channel"]
            quality = job["quality"]

        backend = self._make_backend(channel)

        for idx, unit in enumerate(units):
            if cancel_ev.is_set():
                with self._lock:
                    job["status"] = "cancelled"
                    job["stageText"] = "已取消"
                return

            task = unit["task"]
            with self._lock:
                job["currentIndex"] = idx + 1
                job["stepCurrent"] = 0
                job["stageText"] = f"正在绘制第 {idx + 1}/{len(units)} 张（{unit['label']}）…"

            def on_progress(cur: int, tot: int, text: str, i: int = idx) -> None:
                with self._lock:
                    job["stepCurrent"] = cur
                    job["stepTotal"] = max(1, tot)
                    job["stageText"] = f"第 {i + 1}/{len(units)} 张 · {text}"

            out_name = f"gen_{int(time.time())}_{uuid.uuid4().hex[:8]}.png"
            out_path = self.storage.outputs_dir / out_name
            try:
                if channel == "local_qwen":
                    with self.gpu_lock:
                        res = backend.generate_image(
                            task=task,
                            output_path=out_path,
                            quality=quality,
                            progress_cb=on_progress,
                            cancel_event=cancel_ev,
                        )
                else:
                    res = backend.generate_image(
                        task=task,
                        output_path=out_path,
                        quality=quality,
                        progress_cb=on_progress,
                        cancel_event=cancel_ev,
                    )
            except InterruptedError:
                discard_target = None
                with self._lock:
                    job["status"] = "cancelled"
                    job["stageText"] = "已取消生成"
                    if not job["items"] and not job["rerollWorkId"]:
                        discard_target = (job["sessionId"], job["runId"])
                if discard_target:
                    self.storage.discard_empty_run(*discard_target)
                return

            img_url = f"data/outputs/{out_name}"
            if job["rerollWorkId"]:
                updated = self.storage.replace_work_image(
                    job["rerollWorkId"],
                    img_url,
                    extra_fields={
                        "seed": res.seed,
                        "elapsedSec": res.elapsed_sec,
                        "channel": res.channel_used,
                        "strategy": res.reference_strategy,
                        "charIds": list(task.target_char_ids),
                    },
                )
                item_obj = updated or {
                    "id": job["rerollWorkId"],
                    "charId": task.target_char_ids[0],
                    "charIds": list(task.target_char_ids),
                    "label": unit["label"],
                    "image": img_url,
                    "starred": False,
                    "captionStyle": "none",
                    "captionText": "",
                    "captionedImage": "",
                    "seed": res.seed,
                    "elapsedSec": res.elapsed_sec,
                    "channel": res.channel_used,
                    "strategy": res.reference_strategy,
                }
            else:
                item_obj = {
                    "id": f"w_{uuid.uuid4().hex[:10]}",
                    "charId": task.target_char_ids[0],
                    "charIds": list(task.target_char_ids),
                    "label": unit["label"],
                    "image": img_url,
                    "starred": False,
                    "captionStyle": "none",
                    "captionText": "",
                    "captionedImage": "",
                    "seed": res.seed,
                    "elapsedSec": res.elapsed_sec,
                    "channel": res.channel_used,
                    "strategy": res.reference_strategy,
                }
                self.storage.append_item_to_run(job["sessionId"], job["runId"], item_obj)

            with self._lock:
                job["items"].append(item_obj)
                job["completedCount"] = len(job["items"])

        with self._lock:
            job["status"] = "completed"
            job["stageText"] = f"全部 {len(units)} 张已生成完毕"


class NaiwaServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], repo_root: Path, data_dir: Path | None = None) -> None:
        self.repo_root = repo_root.resolve()
        self.web_root = (self.repo_root / "app" / "web").resolve()
        self.assets_root = (self.repo_root / "assets").resolve()
        self.presets = load_presets(self.repo_root)
        self.storage = StudioStorage(self.repo_root, self.presets, data_dir=data_dir)
        self.gpu_lock = threading.Lock()
        self.jobs = JobManager(self.presets, self.storage, gpu_lock=self.gpu_lock)
        super().__init__(server_address, NaiwaRequestHandler)


class NaiwaRequestHandler(BaseHTTPRequestHandler):
    server: NaiwaServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return  # Keep console clean unless errors occur

    def _scrub_secret(self, text: str) -> str:
        key = str(self.server.storage.get_internal_settings().get("cloud_api_key") or "").strip()
        if key and key in text:
            return text.replace(key, "***")
        return text

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")

    def _send_json(self, status: int, payload: Any) -> None:
        raw_str = self._scrub_secret(json.dumps(payload, ensure_ascii=False))
        raw = raw_str.encode("utf-8")
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_bytes(self, status: int, content_type: str, data: bytes, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        if length > 20 * 1024 * 1024:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("请求格式必须是 JSON 对象")
        return data

    def _serve_file(self, base_dir: Path, rel_path: str) -> None:
        clean = urllib.parse.unquote(rel_path).lstrip("/").replace("\\", "/")
        if ".." in clean.split("/") or "\x00" in clean:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "非法路径访问"})
            return
        try:
            target = (base_dir / clean).resolve()
        except (ValueError, OSError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效路径"})
            return
        if not target.is_relative_to(base_dir) or not target.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"})
            return
        ctype, _ = mimetypes.guess_type(str(target))
        if target.suffix.lower() == ".woff2":
            ctype = "font/woff2"
        elif target.suffix.lower() == ".css":
            ctype = "text/css; charset=utf-8"
        elif target.suffix.lower() == ".js":
            ctype = "application/javascript; charset=utf-8"
        elif not ctype:
            ctype = "application/octet-stream"
        data = target.read_bytes()
        cache = "no-cache" if base_dir == self.server.web_root else "public, max-age=3600"
        self._send_bytes(HTTPStatus.OK, ctype, data, {"Cache-Control": cache})

    def _verify_host_header(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if host and not host.startswith(("127.0.0.1:", "localhost:", "[::1]:", "127.0.0.1", "localhost", "[::1]")):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "仅允许本机回环地址访问"})
            return False
        return True

    def do_GET(self) -> None:  # noqa: N802
        if not self._verify_host_header():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "app": "Naiwa Studio", "version": "2.6"})
            return

        if path == "/api/bootstrap":
            settings = self.server.storage.get_public_settings()
            env_info = inspect_environment(self.server.repo_root, self.server.storage.get_internal_settings())
            self._send_json(
                HTTPStatus.OK,
                {
                    "presets": self.server.presets.to_public_dict(),
                    "customCharacters": self.server.storage.list_custom_characters(),
                    "sessions": self.server.storage.list_sessions(),
                    "settings": settings,
                    "environment": env_info,
                },
            )
            return

        if path == "/api/setup/inspect":
            env_info = inspect_environment(self.server.repo_root, self.server.storage.get_internal_settings())
            self._send_json(HTTPStatus.OK, env_info)
            return

        if path == "/api/settings":
            self._send_json(HTTPStatus.OK, self.server.storage.get_public_settings())
            return

        if path == "/api/sessions":
            self._send_json(HTTPStatus.OK, {"sessions": self.server.storage.list_sessions()})
            return

        if path.startswith("/api/jobs/"):
            job_id = path[len("/api/jobs/"):].strip("/")
            job = self.server.jobs.get_job(job_id)
            if not job:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到生图任务"})
                return
            self._send_json(HTTPStatus.OK, job)
            return

        if path == "/" or path == "/index.html":
            self._serve_file(self.server.web_root, "index.html")
            return
        if path.startswith("/assets/"):
            self._serve_file(self.server.assets_root, path[len("/assets/"):])
            return
        if path.startswith("/data/"):
            # CRITICAL SECURITY BOUNDARY: Strictly serve ONLY image media inside allowlisted subdirs (NEVER settings.json!)
            resolved_media = self.server.storage.resolve_media_url(path.lstrip("/"))
            if resolved_media is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"})
                return
            rel_media = resolved_media.relative_to(self.server.storage.data_dir).as_posix()
            self._serve_file(self.server.storage.data_dir, rel_media)
            return
        self._serve_file(self.server.web_root, path)

    def _verify_local_origin(self) -> bool:
        """Prevent cross-site CSRF & DNS-rebinding calls on mutating endpoints."""
        if not self._verify_host_header():
            return False
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin:
            parsed = urllib.parse.urlparse(origin)
            if parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "拒绝跨站写操作请求"})
                return False
        sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_site and sec_site not in ("same-origin", "same-site", "none"):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "拒绝跨站写操作请求"})
            return False
        return True

    def do_POST(self) -> None:  # noqa: N802
        if not self._verify_local_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            if path == "/api/uploads/style-ref":
                ctype = self.headers.get("Content-Type") or ""
                if "multipart/form-data" in ctype:
                    length = int(self.headers.get("Content-Length") or "0")
                    if length <= 0 or length > 20 * 1024 * 1024:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "上传文件大小超出限制"})
                        return
                    raw_body = self.rfile.read(length)
                    safe_ctype = ctype.replace("\r", "").replace("\n", "")
                    msg = BytesParser(policy=email_default_policy).parsebytes(
                        f"Content-Type: {safe_ctype}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8") + raw_body
                    )
                    file_bytes = None
                    file_name = "ref.png"
                    if msg.is_multipart():
                        for part in msg.iter_parts():
                            if part.get_content_disposition() == "form-data" and part.get_filename():
                                file_name = part.get_filename()
                                file_bytes = part.get_payload(decode=True)
                                break
                    if not file_bytes:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "缺少上传图片文件"})
                        return
                    saved = self.server.storage.save_uploaded_style_ref(file_name, file_bytes)
                    self._send_json(HTTPStatus.OK, saved)
                    return
                # Also accept JSON base64 upload
                body = self._read_json_body()
                b64_data = str(body.get("dataUrl") or "")
                if "," in b64_data:
                    b64_data = b64_data.split(",", 1)[1]
                try:
                    raw_bytes = base64.b64decode(b64_data, validate=True)
                except (ValueError, binascii.Error) as exc:
                    raise ValueError("上传图片数据格式无效") from exc
                saved = self.server.storage.save_uploaded_style_ref(str(body.get("filename") or "ref.png"), raw_bytes)
                self._send_json(HTTPStatus.OK, saved)
                return

            body = self._read_json_body()

            if path == "/api/generate":
                job = self.server.jobs.submit_generation(body)
                self._send_json(HTTPStatus.ACCEPTED, job)
                return

            if path.startswith("/api/jobs/") and path.endswith("/cancel"):
                job_id = path[len("/api/jobs/") : -len("/cancel")].strip("/")
                ok = self.server.jobs.cancel_job(job_id)
                self._send_json(HTTPStatus.OK, {"cancelled": ok})
                return

            if path == "/api/enhance-prompt":
                scene_text = str(body.get("scene") or "")
                style_id = body.get("worldId")
                style = self.server.presets.get_style(style_id) if style_id else None
                enhanced = enhance_scene_prompt(scene_text, style=style)
                self._send_json(HTTPStatus.OK, {"enhanced": enhanced})
                return

            if path == "/api/sessions":
                sess = self.server.storage.create_session(body)
                self._send_json(HTTPStatus.CREATED, sess)
                return

            if path == "/api/works/batch-star":
                ids = [str(x) for x in (body.get("workIds") or [])]
                starred = bool(body.get("starred", True))
                count = self.server.storage.batch_star_works(ids, starred)
                self._send_json(HTTPStatus.OK, {"updated": count})
                return

            if path == "/api/works/batch-delete":
                ids = [str(x) for x in (body.get("workIds") or [])]
                count = self.server.storage.delete_works(ids)
                self._send_json(HTTPStatus.OK, {"deleted": count, "sessions": self.server.storage.list_sessions()})
                return

            if path == "/api/works/export-zip":
                ids = [str(x) for x in (body.get("workIds") or [])]
                zip_bytes = self.server.storage.build_works_zip(ids)
                self._send_bytes(
                    HTTPStatus.OK,
                    "application/zip",
                    zip_bytes,
                    {"Content-Disposition": 'attachment; filename="naiwa-studio-pack.zip"'},
                )
                return

            if path.startswith("/api/works/") and path.endswith("/star"):
                work_id = path[len("/api/works/") : -len("/star")].strip("/")
                starred = body.get("starred")
                item = self.server.storage.toggle_work_star(work_id, starred=starred)
                if not item:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到该作品"})
                    return
                self._send_json(HTTPStatus.OK, item)
                return

            if path.startswith("/api/works/") and path.endswith("/caption"):
                work_id = path[len("/api/works/") : -len("/caption")].strip("/")
                item = self.server.storage.apply_work_caption(
                    work_id,
                    style=str(body.get("captionStyle") or "none"),
                    text=str(body.get("captionText") or ""),
                )
                if not item:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到该作品"})
                    return
                self._send_json(HTTPStatus.OK, item)
                return

            if path == "/api/custom-characters/preview":
                raw_name = str(body.get("name") or "").strip().lstrip("奶")
                trait = str(body.get("trait") or "").strip()
                base_id = str(body.get("baseCharId") or "naiwa")
                channel = str(body.get("channel") or "demo")
                if not raw_name or not trait:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "请填写角色名与外貌特征"})
                    return
                full_name = f"奶{raw_name}"
                base = self.server.presets.get_variant(base_id)
                base_sheet = self.server.presets.resolve_path(base["sheet_path"])
                preview_name = f"cc_prev_{uuid.uuid4().hex[:10]}.png"
                preview_path = self.server.storage.tmp_dir / preview_name

                if channel == "local_qwen":
                    prompt = self.server.presets.custom_template["sheet_prompt_pattern"].format(
                        name=full_name, trait=trait
                    )
                    backend = LocalQwenBackend(self.server.storage.get_internal_settings(), self.server.storage.tmp_dir)
                    with self.server.gpu_lock:
                        backend.generate_custom_sheet(base_sheet, prompt, preview_path)
                else:
                    # Fast preview copy in demo/cloud preview mode
                    from PIL import Image as _Img
                    with _Img.open(base_sheet) as im:
                        im.convert("RGB").save(preview_path, "PNG")

                self._send_json(
                    HTTPStatus.OK,
                    {
                        "name": full_name,
                        "trait": trait,
                        "baseCharId": base_id,
                        "previewUrl": f"data/tmp/{preview_name}",
                    },
                )
                return

            if path == "/api/custom-characters/save":
                name = str(body.get("name") or "").strip()
                trait = str(body.get("trait") or "").strip()
                base_id = str(body.get("baseCharId") or "naiwa")
                preview_url = str(body.get("previewUrl") or "").strip().lstrip("/")
                if not preview_url.startswith("data/tmp/cc_prev_"):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的角色预览地址"})
                    return
                preview_path = self.server.storage.resolve_media_url(preview_url)
                if not name or not preview_path:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "缺少有效的角色三视图预览"})
                    return
                char_rec = self.server.storage.save_custom_character(name, trait, base_id, preview_path)
                self._send_json(HTTPStatus.CREATED, char_rec)
                return

            if path == "/api/setup/test-engine":
                env_info = inspect_environment(self.server.repo_root, self.server.storage.get_internal_settings())
                self._send_json(HTTPStatus.OK, env_info)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"未知接口：{path}"})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_PUT(self) -> None:  # noqa: N802
        if not self._verify_local_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/settings":
            try:
                body = self._read_json_body()
                updated = self.server.storage.update_settings(body)
                self._send_json(HTTPStatus.OK, updated)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "未知接口"})

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._verify_local_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path.startswith("/api/works/"):
            work_id = path[len("/api/works/"):].strip("/")
            count = self.server.storage.delete_works([work_id])
            self._send_json(HTTPStatus.OK, {"deleted": count, "sessions": self.server.storage.list_sessions()})
            return
        if path.startswith("/api/sessions/") and "/runs/" in path:
            rest = path[len("/api/sessions/"):]
            sid, rid = rest.split("/runs/", 1)
            ok = self.server.storage.delete_run(sid.strip("/"), rid.strip("/"))
            if not ok:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "当前只剩 1 个版本，无法删除"})
                return
            self._send_json(HTTPStatus.OK, {"deleted": True, "sessions": self.server.storage.list_sessions()})
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "未知接口"})


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    repo_root: Path | None = None,
    data_dir: Path | None = None,
) -> NaiwaServer:
    root = (repo_root or Path(__file__).resolve().parent.parent).resolve()
    return NaiwaServer((host, port), repo_root=root, data_dir=data_dir)
