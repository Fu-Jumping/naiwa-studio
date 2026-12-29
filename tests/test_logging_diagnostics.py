from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path

import requests

from app.logging_setup import (
    LOGGER_NAME,
    expand_secret_variants,
    redact_text,
    register_secret,
    scrub_home_dir,
    setup_logging,
    shutdown_logging,
)
from app.process_registry import ProcessRegistry, get_global_process_registry, terminate_process_tree
from app.server import create_server

REPO_ROOT = Path(__file__).resolve().parent.parent


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _force_kill_pid_best_effort(pid: int) -> None:
    if pid <= 0 or not _is_pid_running(pid):
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
                check=False,
            )
        else:
            os.kill(pid, 9)
    except Exception:
        pass


def _spawn_tree_sleeper(pid_file: Path) -> subprocess.Popen[bytes]:
    script = (
        "import pathlib, subprocess, sys, time\n"
        f"pid_file = pathlib.Path({str(pid_file)!r})\n"
        "grand = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "pid_file.write_text(f'{grand.pid}', encoding='utf-8')\n"
        "time.sleep(60)\n"
    )
    kwargs: dict[str, object] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "nt":
        kwargs["creationflags"] = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen([sys.executable, "-c", script], **kwargs)  # type: ignore[arg-type]


def _spawn_simple_sleeper() -> subprocess.Popen[bytes]:
    kwargs: dict[str, object] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "nt":
        kwargs["creationflags"] = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)  # type: ignore[arg-type]


def _wait_for_pid_file(pid_file: Path, timeout: float = 5.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pid_file.is_file():
            raw = pid_file.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                return int(raw)
        time.sleep(0.05)
    raise AssertionError(f"Grandchild PID file not populated within {timeout}s")


class TestLoggingAndDiagnostics(unittest.TestCase):
    def tearDown(self) -> None:
        shutdown_logging()

    def test_setup_logging_idempotent_and_switches_dir_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            p1 = setup_logging(Path(d1))
            logger = logging.getLogger(LOGGER_NAME)
            count1 = len(logger.handlers)
            self.assertEqual(count1, 1)

            # Calling again with the same path must not add duplicate handlers
            p1_again = setup_logging(Path(d1))
            self.assertEqual(p1, p1_again)
            self.assertEqual(len(logger.handlers), 1)
            logging.getLogger("naiwa.test").info("hello first dir")

            # Switching to a second directory must close and detach the first file handle
            p2 = setup_logging(Path(d2))
            self.assertNotEqual(p1, p2)
            self.assertEqual(len(logger.handlers), 1)
            logging.getLogger("naiwa.test").info("hello second dir")

            self.assertIn("hello first dir", p1.read_text(encoding="utf-8"))
            self.assertIn("hello second dir", p2.read_text(encoding="utf-8"))
            # Shutdown before TemporaryDirectory exit so Windows releases log handles
            shutdown_logging()
            self.assertEqual(len(logger.handlers), 0)

    def test_secret_redaction_and_home_dir_scrub(self) -> None:
        fake_secret = "my-ultra-secret-token-987654"
        register_secret(fake_secret)
        sample = f"key={fake_secret} openai=sk-abcdefghijklmnop1234 auth=Bearer superSecretBearerValue"
        redacted = redact_text(sample)
        self.assertNotIn(fake_secret, redacted)
        self.assertNotIn("sk-abcdefghijklmnop1234", redacted)
        self.assertNotIn("superSecretBearerValue", redacted)
        self.assertIn("Bearer ***", redacted)

        home = str(Path.home())
        self.assertNotIn(home, scrub_home_dir(f"path={home}/project"))

    def test_diagnostics_export_zip_and_origin_guard(self) -> None:
        fake_key = "sk-DiagTestSecretKey1234567890"
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "studio_data"
            server = create_server(host="127.0.0.1", port=0, repo_root=REPO_ROOT, data_dir=data_dir)
            port = server.server_address[1]
            base = f"http://127.0.0.1:{port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # Save a fake secret and write a desktop_error.log entry referencing it
                r_set = requests.put(
                    f"{base}/api/settings",
                    json={"cloud_api_key": fake_key, "cloud_api_base": "https://api.openai.com/v1"},
                    headers={"Origin": base},
                    timeout=5,
                )
                self.assertEqual(r_set.status_code, 200)
                logging.getLogger("naiwa.test").error("leaked? %s auth=Bearer xyz123456", fake_key)
                (data_dir / "desktop_error.log").write_text(f"err={fake_key} home={Path.home()}\n", encoding="utf-8")

                # Cross-origin must return 403
                r_bad_origin = requests.post(
                    f"{base}/api/diagnostics/export",
                    json={},
                    headers={"Origin": "https://evil.example"},
                    timeout=5,
                )
                self.assertEqual(r_bad_origin.status_code, 403)

                # Same-origin export returns valid redacted ZIP
                r_ok = requests.post(
                    f"{base}/api/diagnostics/export",
                    json={},
                    headers={"Origin": base},
                    timeout=15,
                )
                self.assertEqual(r_ok.status_code, 200)
                self.assertEqual(r_ok.headers.get("Content-Type"), "application/zip")
                self.assertIn("naiwa-diagnostics-", r_ok.headers.get("Content-Disposition", ""))

                with zipfile.ZipFile(io.BytesIO(r_ok.content), "r") as zf:
                    names = set(zf.namelist())
                    self.assertIn("environment.json", names)
                    self.assertIn("settings.json", names)
                    self.assertIn("system.json", names)
                    self.assertIn("desktop_error.log", names)
                    self.assertTrue(any(n.startswith("logs/naiwa.log") for n in names))
                    for n in names:
                        text = zf.read(n).decode("utf-8", errors="replace")
                        self.assertNotIn(fake_key, text, f"Secret leaked inside {n}")
                        self.assertNotIn("xyz123456", text, f"Bearer token leaked inside {n}")
                    sys_info = json.loads(zf.read("system.json").decode("utf-8"))
                    self.assertIn("appVersion", sys_info)
                    self.assertIn("platform", sys_info)
                    self.assertIn("python", sys_info)
                    settings_info = json.loads(zf.read("settings.json").decode("utf-8"))
                    self.assertNotIn("cloud_api_key", settings_info)
                    self.assertTrue(settings_info.get("cloud_api_key_set"))
            finally:
                server.shutdown_workers(timeout=2.0)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2.0)

    def test_redaction_covers_srv02_headers_json_queries_and_http22_escapes(self) -> None:
        esc_secret = 'escSec"quote\\slash密钥'
        variants = expand_secret_variants(esc_secret)
        self.assertIn(esc_secret, variants)
        self.assertIn(json.dumps(esc_secret, ensure_ascii=True)[1:-1], variants)
        self.assertIn(json.dumps(esc_secret, ensure_ascii=False)[1:-1], variants)

        header_lines = "\n".join(
            [
                "Authorization: Bearer tokBearer111",
                "Authorization: Key tokKey222",
                "Authorization: Basic dXNlcjpwYXNzMTIzNA==",
                'Authorization: Digest username="mufasa", realm="test", response="digestResp333"',
                "Authorization: Token tokToken444",
                "Authorization: rawAuthTok555",
                "Proxy-Authorization: Basic cHJveHl1c2VyOnByb3h5cGFzczY2Ng==",
                "x-api-key: xApiKey777",
                "x-goog-api-key: xGoogKey888",
                "api-key: azureApiKey999",
                "apikey: prunaApiKey000",
                "xi-api-key: elevenKeyAAA",
                "x-fal-key: falId:falSecBBB",
                "x-auth-token: xAuthTokCCC",
                "x-dashscope-api-key: dashScopeDDD",
                "CF-Access-Client-Id: cfClientIdEEE",
                "CF-Access-Client-Secret: cfClientSecFFF",
                "Cookie: session=sessGGG; csrf=csrfHHH",
                "Set-Cookie: sid=setCookieIII; Path=/; HttpOnly",
                "mj-api-secret: mjSecJJJ",
                "x-cashu: cashuKKK",
            ]
        )
        red_hdr = redact_text(header_lines)
        for leak in (
            "tokBearer111",
            "tokKey222",
            "dXNlcjpwYXNzMTIzNA==",
            "digestResp333",
            "mufasa",
            "tokToken444",
            "rawAuthTok555",
            "cHJveHl1c2VyOnByb3h5cGFzczY2Ng==",
            "xApiKey777",
            "xGoogKey888",
            "azureApiKey999",
            "prunaApiKey000",
            "elevenKeyAAA",
            "falId",
            "falSecBBB",
            "xAuthTokCCC",
            "dashScopeDDD",
            "cfClientIdEEE",
            "cfClientSecFFF",
            "sessGGG",
            "csrfHHH",
            "setCookieIII",
            "mjSecJJJ",
            "cashuKKK",
        ):
            self.assertNotIn(leak, red_hdr, f"Header leak: {leak} in {red_hdr}")
        self.assertIn("Authorization: Bearer ***", red_hdr)
        self.assertIn("Proxy-Authorization: Basic ***", red_hdr)

        json_payload = json.dumps(
            {
                "x-api-key": "jXApi111",
                "xi-api-key": "jXiApi222",
                "api-key": "jAzure333",
                "apikey": "jPruna444",
                "x-fal-key": "jFal555",
                "x-dashscope-api-key": "jDash666",
                "cf-access-client-id": "jCfId777",
                "cf-access-client-secret": "jCfSec888",
                "authorization": "Basic amJhc2ljOTk5",
                "proxy-authorization": "Basic cHJveHk5OTk=",
                "cookie": "sid=jCookieAAA; other=jCookieBBB",
                "set-cookie": "sid=jSetCookieCCC; HttpOnly",
                "client_secret": "jClientSecDDD",
                "password": "jPasswordEEE",
                "token": "jTokFFF",
                "secret": "jSecGGG",
                "emptyKey": "",
                "apiKey": "",
                "error_echo": f"rejected {esc_secret}",
            },
            ensure_ascii=True,
        )
        nested_escaped = json.dumps({"nested": json.dumps({"x-api-key": "escNestedKeyZZZ", "api-key": "escNestedAzYYY"})})
        pydict_repr = "{'xi-api-key': 'pyXiKey123', 'Cookie': 'a=pyCookie456; b=pyCookie789'}"
        red_json = redact_text(json_payload + "\n" + nested_escaped + "\n" + pydict_repr, extra_secrets=(esc_secret,))
        for leak in (
            "jXApi111",
            "jXiApi222",
            "jAzure333",
            "jPruna444",
            "jFal555",
            "jDash666",
            "jCfId777",
            "jCfSec888",
            "amJhc2ljOTk5",
            "cHJveHk5OTk=",
            "jCookieAAA",
            "jCookieBBB",
            "jSetCookieCCC",
            "jClientSecDDD",
            "jPasswordEEE",
            "jTokFFF",
            "jSecGGG",
            "escNestedKeyZZZ",
            "escNestedAzYYY",
            "pyXiKey123",
            "pyCookie456",
            "pyCookie789",
            json.dumps(esc_secret, ensure_ascii=True)[1:-1],
        ):
            self.assertNotIn(leak, red_json, f"JSON leak: {leak}")
        self.assertIn('"apiKey": ""', red_json)

        url_samples = "\n".join(
            [
                "https://a.example/img?key=qKey1&api_key=qApiKey2&apikey=qApikey3&token=qTok4&access_token=qAcc5",
                "https://b.example/v?signature=qSig6&Signature=qSigCap7&X-Amz-Signature=qAmz8&X-Oss-Signature=qOss9",
                'url="https://c.example/x?X-Tos-Signature=qTos10&sig=qShort11&auth=qAuth12"',
                "https://d.example/r?next=https%3A%2F%2Fe.example%2Fimg%3Fkey%3DencKey13%26token%3DencTok14&ok=1",
                "https://f.example/u?key=uniKey15\\u0026sig=uniSig16\\u0026keep=yes",
                "https://g.example/safe?monkey=visible&ok=1",
            ]
        )
        red_urls = redact_text(url_samples)
        for leak in (
            "qKey1",
            "qApiKey2",
            "qApikey3",
            "qTok4",
            "qAcc5",
            "qSig6",
            "qSigCap7",
            "qAmz8",
            "qOss9",
            "qTos10",
            "qShort11",
            "qAuth12",
            "encKey13",
            "encTok14",
            "uniKey15",
            "uniSig16",
        ):
            self.assertNotIn(leak, red_urls, f"Query param leak: {leak} in {red_urls}")
        self.assertIn("monkey=visible", red_urls)
        self.assertIn("&ok=1", red_urls)

    def test_diagnostics_export_redacts_srv02_and_json_escaped_secret(self) -> None:
        esc_secret = 'diag"esc\\secret987654'
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "studio_data"
            server = create_server(host="127.0.0.1", port=0, repo_root=REPO_ROOT, data_dir=data_dir)
            port = server.server_address[1]
            base = f"http://127.0.0.1:{port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                register_secret(esc_secret)
                logs_dir = data_dir / "logs"
                logs_dir.mkdir(parents=True, exist_ok=True)
                audit_line = json.dumps(
                    {
                        "headers": {
                            "api-key": "auditAzureKey111",
                            "xi-api-key": "auditXiKey222",
                            "x-fal-key": "auditFalKey333",
                            "x-dashscope-api-key": "auditDashKey444",
                            "CF-Access-Client-Id": "auditCfId555",
                            "Cookie": "sid=auditCookie666; csrf=auditCsrf777",
                        },
                        "raw": (
                            "api-key: rawAz888\n"
                            "apikey: rawPruna999\n"
                            "Authorization: rawAuthAAA\n"
                            "Proxy-Authorization: Basic cHJveHlBdWRpdEJCQg==\n"
                            "https://cdn.example/f?X-Tos-Signature=auditTosCCC&X-Oss-Signature=auditOssDDD\n"
                        ),
                        "echo": f"failed with {esc_secret}",
                    },
                    ensure_ascii=True,
                )
                (logs_dir / "cloud_audit.jsonl").write_text(audit_line + "\n", encoding="utf-8")

                r_ok = requests.post(
                    f"{base}/api/diagnostics/export",
                    json={},
                    headers={"Origin": base},
                    timeout=15,
                )
                self.assertEqual(r_ok.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(r_ok.content), "r") as zf:
                    self.assertIn("logs/cloud_audit.jsonl", zf.namelist())
                    audit_out = zf.read("logs/cloud_audit.jsonl").decode("utf-8", errors="replace")
                    for leak in (
                        "auditAzureKey111",
                        "auditXiKey222",
                        "auditFalKey333",
                        "auditDashKey444",
                        "auditCfId555",
                        "auditCookie666",
                        "auditCsrf777",
                        "rawAz888",
                        "rawPruna999",
                        "rawAuthAAA",
                        "cHJveHlBdWRpdEJCQg==",
                        "auditTosCCC",
                        "auditOssDDD",
                        esc_secret,
                        json.dumps(esc_secret)[1:-1],
                    ):
                        self.assertNotIn(leak, audit_out, f"Diagnostics audit leak: {leak}")
            finally:
                server.shutdown_workers(timeout=2.0)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2.0)

    def test_process_registry_tree_kill_seal_and_job_termination(self) -> None:
        self.assertIs(get_global_process_registry(), get_global_process_registry())
        reg = ProcessRegistry()
        grand_pid = 0
        parent: subprocess.Popen[bytes] | None = None
        job_a_proc: subprocess.Popen[bytes] | None = None
        job_b_proc: subprocess.Popen[bytes] | None = None
        late_proc: subprocess.Popen[bytes] | None = None

        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "grand.pid"
            try:
                # 1. Real parent + grandchild tree kill
                parent = _spawn_tree_sleeper(pid_file)
                grand_pid = _wait_for_pid_file(pid_file)
                self.assertTrue(_is_pid_running(parent.pid))
                self.assertTrue(_is_pid_running(grand_pid))
                self.assertTrue(reg.register(parent, kind="ffmpeg", job_id="tree-job"))
                self.assertEqual(reg.active_count(kind="ffmpeg"), 1)
                self.assertEqual(reg.active_count(kind="setup"), 0)

                terminate_process_tree(parent, grace_sec=1.5)
                reg.unregister(parent)
                self.assertEqual(reg.active_count(), 0)
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and (_is_pid_running(parent.pid) or _is_pid_running(grand_pid)):
                    time.sleep(0.05)
                self.assertFalse(_is_pid_running(parent.pid), "Parent process survived terminate_process_tree")
                self.assertFalse(_is_pid_running(grand_pid), "Grandchild process survived terminate_process_tree")

                # 2. terminate_by_job isolates target job
                job_a_proc = _spawn_simple_sleeper()
                job_b_proc = _spawn_simple_sleeper()
                self.assertTrue(reg.register(job_a_proc, kind="ffmpeg", job_id="job-a"))
                self.assertTrue(reg.register(job_b_proc, kind="setup", job_id="job-b"))
                self.assertEqual(reg.terminate_by_job("job-a", grace_sec=1.0), 1)
                self.assertIsNotNone(job_a_proc.poll())
                self.assertIsNone(job_b_proc.poll())
                self.assertEqual(reg.active_count(), 1)

                # 3. Filtered kind termination without seal leaves registry open
                self.assertEqual(reg.seal_and_terminate_all(kind="ffmpeg", grace_sec=1.0), 0)
                self.assertFalse(reg.is_sealed())
                self.assertEqual(reg.active_count(kind="setup"), 1)

                # 4. Full seal terminates remaining processes and rejects late spawns
                self.assertEqual(reg.seal_and_terminate_all(grace_sec=1.0), 1)
                self.assertTrue(reg.is_sealed())
                self.assertEqual(reg.active_count(), 0)
                self.assertIsNotNone(job_b_proc.poll())

                late_proc = _spawn_simple_sleeper()
                accepted = reg.register(late_proc, kind="setup", job_id="late")
                self.assertFalse(accepted)
                self.assertIsNotNone(late_proc.poll(), "Late process spawned after seal was not terminated")

                # 5. reset_for_testing clears sealed state
                reg.reset_for_testing()
                self.assertFalse(reg.is_sealed())
                self.assertEqual(reg.active_count(), 0)

                # 6. active_count() closes stdio pipes when pruning exited processes
                done_proc = subprocess.Popen(
                    [sys.executable, "-c", "print('bye')"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                done_proc.wait(timeout=5.0)
                self.assertTrue(reg.register(done_proc, kind="setup", job_id="done"))
                self.assertEqual(reg.active_count(), 0)
                self.assertTrue(done_proc.stdout is None or done_proc.stdout.closed)
                self.assertTrue(done_proc.stderr is None or done_proc.stderr.closed)
            finally:
                for p in (parent, job_a_proc, job_b_proc, late_proc):
                    if p is not None:
                        _force_kill_pid_best_effort(p.pid)
                if grand_pid:
                    _force_kill_pid_best_effort(grand_pid)

    def test_redact_text_delimiter_secrets_and_short_keywords(self) -> None:
        cases = [
            ("err token=sk-12345678.SUPERSECRET end", "sk-12345678.SUPERSECRET", "SUPERSECRET"),
            ("err FK-123456/SECRET_PARTB", "FK-123456/SECRET_PARTB", "SECRET_PARTB"),
            ("x-api-key: partA&SECRET_PARTB\n", "partA&SECRET_PARTB", "SECRET_PARTB"),
            ("Authorization: Bearer partA;SECRET_PARTB", "partA;SECRET_PARTB", "SECRET_PARTB"),
            ("?key=partA)SECRET_PARTB", "partA)SECRET_PARTB", "SECRET_PARTB"),
            ("?key=partA]SECRET_PARTB", "partA]SECRET_PARTB", "SECRET_PARTB"),
        ]
        for text, secret, tail in cases:
            red = redact_text(text, extra_secrets=(secret,))
            self.assertNotIn(tail, red, f"Tail leaked for {secret!r}: {red!r}")
            self.assertNotIn(secret, red, f"Full secret leaked for {secret!r}: {red!r}")

        # Short keywords passed via extra_secrets must redact in value contexts without mangling header/JSON keys
        for kw in ("secret", "token", "pass", "passwd"):
            self.assertEqual(redact_text(f"err={kw}", extra_secrets=(kw,)), "err=***")
            self.assertEqual(redact_text(f"msg: {kw}", extra_secrets=(kw,)), "msg: ***")
            self.assertEqual(redact_text(f'{{"msg": "{kw}"}}', extra_secrets=(kw,)), '{"msg": "***"}')
            if kw != "pass":
                self.assertIn(f'"{kw}": "***"', redact_text(f'{{"{kw}": "realVal99"}}', extra_secrets=(kw,)))
            else:
                self.assertIn('"pass":', redact_text('{"pass": "pass"}', extra_secrets=("pass",)))
        fal_red = redact_text("x-fal-key: realFalSecret", extra_secrets=("fal-k",))
        self.assertIn("x-fal-key: ***", fal_red)
        self.assertNotIn("x-***ey", fal_red)


if __name__ == "__main__":
    unittest.main()
