"""Offline regression tests exercising the CLI and the actual FastAPI worker."""
import asyncio
import csv
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

# Override deployment settings for the import-time runtime defaults and for
# every offline CLI process, without requiring developers to change .env.
TEST_ENV = {
    "CURRENCY": "CZK", "OUTPUT_PREFIX": "erpnext_coa",
    "PROVIDER": "siliconflow", "TRANSLATE_ENABLED": "false",
    "SILICONFLOW_API_KEY": "", "OPENROUTER_API_KEY": "",
    "OPENAI_API_KEY": "", "GEMINI_API_KEY": "",
    "MAX_WORKERS": "16", "BATCH_SIZE": "8", "LIMIT": "131",
    "PYTHON_DOTENV_DISABLED": "1",
}
with patch.dict(os.environ, TEST_ENV):
    import web.server as server

ROOT = Path(__file__).resolve().parents[1]


class ConverterTests(unittest.TestCase):
    def test_cli_default_commercial_and_public_sector(self):
        with tempfile.TemporaryDirectory() as output:
            for mode, expected in (("commercial", 309), ("public_sector", 289)):
                proc = subprocess.run(
                    [sys.executable, str(ROOT / "erpnext_coa_translator.py"),
                     "--mode", mode, "--offline", "--output-dir", output],
                    cwd=output, env={**os.environ, **TEST_ENV},
                    capture_output=True, text=True, timeout=30
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                path, = Path(output).glob(f"*_{mode}_*.csv")
                with path.open(encoding="utf-8") as f:
                    rows = list(csv.DictReader(f))
                self.assertEqual(len(rows), expected + 5)
                self.assertTrue(all(r["Account Currency"] == "CZK" for r in rows))

    def test_worker_configuration_and_credentials_are_isolated(self):
        try:
            server._apply_runtime_config(server._validate_settings({
                "provider": "openai", "model": "fixture",
                "output_prefix": "previous", "currency": "EUR",
            }), "synthetic-only")
            self.assertEqual(server.te.PROVIDERS["openai"]["api_key"], "synthetic-only")
            default = server._validate_settings({"provider": "gemini"})
            server._apply_runtime_config(default, "")
            self.assertEqual(server.converter.CURRENCY, "CZK")
            self.assertEqual(server.converter.OUTPUT_PREFIX, "erpnext_coa")
            self.assertEqual(server.te.PROVIDERS["openai"]["model"],
                             server._PROVIDER_DEFAULTS["openai"]["model"])
            self.assertTrue(all(not p["api_key"] for p in server.te.PROVIDERS.values()))
            server.te.MAX_WORKERS = 1
            self.assertEqual(server.te._pick_worker_count(100), 1)
        finally:
            server._reset_provider_config()

    def test_actual_web_worker_validation_and_download(self):
        with TestClient(server.app) as client:
            self.assertEqual(client.get("/").status_code, 200)
            self.assertEqual(client.get("/api/health").status_code, 200)
            invalid = (
                [], {"mode": 1}, {"provider": "unknown"},
                {"output_prefix": "../outside"}, {"output_prefix": "/tmp/outside"},
                {"output_prefix": r"C:\outside"}, {"currency": "CZK\nUSD"},
                {"translate_enabled": True, "translate_langs": "en,zh,de"},
                {"translate_enabled": True, "translate_langs": "abc"},
                {"translate_enabled": "false"}, {"max_workers": 0},
                {"batch_size": 0}, {"limit": -1},
                {"max_workers": 100000}, {"batch_size": "2"},
            )
            for payload in invalid:
                with self.subTest(payload=payload):
                    r = client.post("/api/jobs", data={"settings_json": json.dumps(payload)})
                    self.assertEqual(r.status_code, 400, r.text)
            xml_path = ROOT / "data/public_sector_data/uctosnova.xml"
            xml = xml_path.read_bytes()
            r = client.post("/api/jobs", data={"settings_json": "{}"},
                            files={"file": ("input.xml", xml)})
            self.assertEqual(r.status_code, 400)
            with patch.object(server, "MAX_UPLOAD_BYTES", 5):
                r = client.post("/api/jobs", data={"settings_json": "{}"},
                                files={"file": ("input.csv", b"123456")})
                self.assertEqual(r.status_code, 413)
            missing_headers = b"account_number,name_cz,account_class\n011,Software,0\n"
            jobs_before = len(server._jobs)
            r = client.post("/api/jobs", files={"file": ("input.csv", missing_headers)})
            self.assertEqual(r.status_code, 400, r.text)
            self.assertEqual(len(server._jobs), jobs_before)
            for payload, files, expected_count, expected_currency in (
                ({"currency":"EUR", "output_prefix":"first", "offline":True}, None, 309, "EUR"),
                ({"mode":"public_sector","offline":True},
                 {"file":("input.xml",xml)}, 289, "CZK"),
            ):
                r = client.post("/api/jobs", data={"settings_json":json.dumps(payload),
                                               "api_key": "synthetic-only"}, files=files)
                self.assertEqual(r.status_code, 200, r.text)
                job_id = r.json()["id"]
                self.assertNotIn("synthetic-only", r.text)
                for _ in range(100):
                    data = client.get(f"/api/jobs/{job_id}").json()
                    if data["status"] in ("done","error"):
                        break
                    time.sleep(.05)
                self.assertEqual(data["status"], "done", data)
                res = client.get(f"/api/jobs/{job_id}/download")
                self.assertEqual(res.status_code, 200, res.text)
                rows = list(csv.DictReader(io.StringIO(res.text)))
                self.assertEqual(len(rows), expected_count + 5)
                self.assertTrue(all(r["Account Currency"] == expected_currency for r in rows))
                self.assertTrue(Path(server._jobs[job_id].output_path).is_relative_to(
                    Path(server._jobs[job_id].work_dir) / "out"))
                self.assertIsNone(server._jobs[job_id].api_key)
                self.assertTrue(all(not p["api_key"] for p in server.te.PROVIDERS.values()))
                events = client.get(f"/api/jobs/{job_id}/events")
                self.assertIn('"type": "done"', events.text)


    def test_request_body_limit_rejects_before_form_parsing(self):
        from starlette.formparsers import MultiPartParser
        with TestClient(server.app) as client:
            with patch.object(server, "MAX_UPLOAD_BYTES", 16), \
                    patch.object(server, "MAX_MULTIPART_OVERHEAD_BYTES", 128), \
                    patch.object(MultiPartParser, "parse") as parse:
                r = client.post("/api/jobs", files={"file": ("input.csv", b"x" * 512)})
                self.assertEqual(r.status_code, 413, r.text)
                parse.assert_not_called()

    def test_chunked_and_understated_length_abort_before_unbounded_spooling(self):
        from starlette import formparsers
        header = (b"--testboundary\r\nContent-Disposition: form-data; "
                  b'name="file"; filename="input.csv"\r\n'
                  b"Content-Type: application/octet-stream\r\n\r\n")
        original = formparsers.SpooledTemporaryFile
        for extra_headers in ([], [(b"content-length", b"1")]):
            with self.subTest(extra_headers=extra_headers):
                files = []
                messages = iter([
                    {"type": "http.request", "body": header+b"x"*100, "more_body": True},
                    {"type": "http.request", "body": b"x"*256, "more_body": True},
                ])
                sent = []
                def spool(*args, **kwargs):
                    file = original(*args, **kwargs)
                    files.append(file)
                    return file
                async def receive():
                    return next(messages)
                async def send(message):
                    sent.append(message)
                scope = {
                    "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                    "method": "POST", "scheme": "http", "path": "/api/jobs",
                    "raw_path": b"/api/jobs", "root_path": "", "query_string": b"",
                    "headers": [(b"content-type", b"multipart/form-data; boundary=testboundary"),
                                *extra_headers],
                    "client": ("127.0.0.1", 1), "server": ("testserver", 80),
                }
                with patch.object(server, "MAX_UPLOAD_BYTES", 16), \
                        patch.object(server, "MAX_MULTIPART_OVERHEAD_BYTES", 256), \
                        patch.object(formparsers, "SpooledTemporaryFile", side_effect=spool):
                    asyncio.run(server.app(scope, receive, send))
                self.assertEqual(sent[0]["status"], 413, sent)
                self.assertTrue(files)
                self.assertTrue(all(f.closed for f in files))
