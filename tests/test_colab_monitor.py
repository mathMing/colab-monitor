"""Unit and HTTP API tests for colab_monitor (mocked, zero real VMs)."""

from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from colab_cli.client import AssignmentVariant, ColabRequestError  # noqa: E402
from google.oauth2.credentials import Credentials  # noqa: E402

from colab_monitor import colab_backend as cb  # noqa: E402
from colab_monitor import controller as ctl  # noqa: E402
from colab_monitor import paths as cm_paths  # noqa: E402
from colab_monitor import server as cm_server  # noqa: E402


class PathsTests(unittest.TestCase):
    def test_resource_path_normal_and_frozen(self) -> None:
        normal = cm_paths.resource_path("static", "index.html")
        self.assertTrue(normal.is_file())

        with tempfile.TemporaryDirectory() as td:
            meipass = Path(td)
            bundled = meipass / "colab_monitor" / "static"
            bundled.mkdir(parents=True)
            (bundled / "index.html").write_text("hi", encoding="utf-8")
            with patch.object(sys, "frozen", True, create=True), patch.object(
                sys, "_MEIPASS", str(meipass), create=True
            ):
                resolved = cm_paths.resource_path("static", "index.html")
                self.assertEqual(resolved, bundled / "index.html")

    def test_data_and_config_dirs(self) -> None:
        self.assertTrue(cm_paths.get_data_dir().is_dir())
        self.assertTrue(cm_paths.get_config_dir().is_dir())
        self.assertEqual(cm_paths.default_log_path().name, "colab_availability.csv")


class BackendTests(unittest.TestCase):
    def test_parse_targets_and_region_and_url(self) -> None:
        self.assertEqual(cb.parse_targets("h100, a100, A100, v6e1"), ["H100", "A100", "V6E1"])
        with self.assertRaises(ValueError):
            cb.parse_targets("B200")
        self.assertEqual(cb.extract_region("gpu-l4-s-ase1b0-example12345"), "asia-east1")
        self.assertEqual(cb.extract_region("m-s-use4a1-example67890"), "us-east4")
        url = cb.build_colab_browser_url("ep-123")
        self.assertIn("dbu=%2Ftun%2Fm%2Fep-123", url)
        self.assertTrue(url.endswith("#datalabBackendUrl=https://colab.research.google.com/tun/m/ep-123"))

    def test_oauth_start_complete_logout_with_file_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "cfg"
            backend = cb.ColabBackend(config_dir=cfg_dir)

            fake_creds = Credentials(
                token="tok-123",
                refresh_token="ref-123",
                token_uri="https://oauth2.googleapis.com/token",
                client_id="cid",
                client_secret="csec",
                expiry=dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
                + dt.timedelta(hours=1),
            )
            fake_flow = MagicMock()
            fake_flow.authorization_url.return_value = ("https://accounts.google.com/o/oauth2/auth?x=1", "st")
            fake_flow.fetch_token.return_value = {"scope": ["openid"]}
            fake_flow.credentials = fake_creds
            fake_flow.oauth2session = MagicMock()

            fake_resp = MagicMock(ok=True)
            fake_resp.json.return_value = {"email": "tester@example.com"}

            with patch.object(cb, "load_oauth_client_config", return_value={"installed": {}}), \
                 patch.object(cb.InstalledAppFlow, "from_client_config", return_value=fake_flow), \
                 patch.object(cb.colab_auth, "_get_token_from_keyring", return_value=None), \
                 patch.object(cb.colab_auth, "_save_token_to_keyring", side_effect=RuntimeError("no keyring")), \
                 patch.object(cb.colab_auth, "clear_oauth_token", return_value=True), \
                 patch.object(cb.AuthorizedSession, "get", return_value=fake_resp):
                started = backend.start_oauth_login(open_browser=False)
                self.assertIn("accounts.google.com", started["auth_url"])

                status = backend.complete_oauth_login("4/0Atestcode")
                self.assertTrue(status["authenticated"])
                self.assertEqual(status["email"], "tester@example.com")
                self.assertEqual(status["storage"], "file")
                self.assertTrue((cfg_dir / "token.json").is_file())

                out = backend.logout()
                self.assertFalse(out["authenticated"])
                self.assertFalse((cfg_dir / "token.json").exists())

    def test_allocate_runtime_single_shape_guard_and_classification(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backend = cb.ColabBackend(config_dir=Path(td))
            fake_client = MagicMock()
            fake_client._build_assign_url.return_value = "https://colab.research.google.com/tun/m/assign"

            resp_obj = MagicMock()
            resp_obj.status_code = 503
            err_503 = ColabRequestError("503", MagicMock(), resp_obj, "Service Unavailable")
            fake_client._issue_request.side_effect = [
                MagicMock(token="xsrf-1"),
                err_503,
            ]

            with patch.object(backend, "_build_client", return_value=fake_client):
                res = backend.allocate_runtime("H100", high_mem=True, timeout=30)

            self.assertEqual(res["status"], "UNAVAILABLE_503")
            # Ensure H100 received Shape.STANDARD even when high_mem=True
            first_call_shape = fake_client._build_assign_url.call_args_list[0].args[3]
            self.assertEqual(first_call_shape, cb.Shape.STANDARD)

            # A100 should pass Shape.HIGH_RAM when high_mem=True
            fake_client.reset_mock()
            fake_client._issue_request.side_effect = [
                MagicMock(token="xsrf-2"),
                cb.PostAssignmentResponse(
                    accelerator=cb.Accelerator.A100,
                    endpoint="gpu-a100-s-use1-abc",
                    runtimeProxyInfo={"token": "t", "tokenExpiresInSeconds": 3600, "url": "https://x"},
                    variant=AssignmentVariant.GPU,
                ),
            ]
            with patch.object(backend, "_build_client", return_value=fake_client):
                res_ok = backend.allocate_runtime("A100", high_mem=True, timeout=30)
            self.assertEqual(res_ok["status"], "AVAILABLE")
            self.assertEqual(res_ok["endpoint"], "gpu-a100-s-use1-abc")
            a100_shape = fake_client._build_assign_url.call_args_list[0].args[3]
            self.assertEqual(a100_shape, cb.Shape.HIGH_RAM)


class ControllerAndServerTests(unittest.TestCase):
    def test_heatmap_and_controller_probe_grab_orphan_and_http_api(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "avail.csv"
            ctl.append_csv_row(
                csv_path,
                {
                    "timestamp": "2026-12-08T10:00:00",
                    "local_hour": 10,
                    "mode": "probe",
                    "target": "H100",
                    "status": "UNAVAILABLE_503",
                    "duration_sec": 30.2,
                    "session_or_endpoint": "",
                    "balance_cu": 950.0,
                    "active_sessions": 1,
                    "detail": "503",
                },
            )
            ctl.append_csv_row(
                csv_path,
                {
                    "timestamp": "2026-12-08T10:05:00",
                    "local_hour": 10,
                    "mode": "probe",
                    "target": "H100",
                    "status": "AVAILABLE_AFTER_TIMEOUT",
                    "duration_sec": 44.0,
                    "session_or_endpoint": "ep-1",
                    "balance_cu": 950.0,
                    "active_sessions": 1,
                    "detail": "ok",
                },
            )
            rows = ctl.read_csv_history(csv_path)
            stats, heatmap = ctl.aggregate_history(rows)
            self.assertEqual(len(heatmap), 7)
            self.assertTrue(all(len(v) == 24 for v in heatmap.values()))
            self.assertEqual(stats["H100"]["hit_rate"], 50.0)
            self.assertEqual(heatmap["H100"][10]["rate"], 50.0)

            backend = MagicMock()
            backend.get_auth_status.return_value = {
                "authenticated": True,
                "email": "user@example.com",
                "storage": "keyring",
                "error": "",
            }
            backend.get_usage.return_value = {
                "balance_cu": 950.0,
                "usage_rate": 2.0,
                "active_sessions": 1,
                "eligible_gpus": ["A100", "L4", "T4"],
                "eligible_tpus": ["V6E1"],
            }
            backend.list_sessions.return_value = {}
            backend.allocate_runtime.return_value = {
                "status": "AVAILABLE",
                "endpoint": "gpu-a100-s-1",
                "browser_url": "https://colab.research.google.com/notebooks/empty.ipynb#test",
                "detail": "Session READY",
            }
            backend.stop_runtime.return_value = (True, "Stopped")
            backend.start_oauth_login.return_value = {
                "auth_url": "https://accounts.google.com/o/oauth2/auth?demo=1"
            }
            backend.complete_oauth_login.return_value = {
                "authenticated": True,
                "email": "user@example.com",
                "storage": "keyring",
                "error": "",
            }
            backend.logout.return_value = {
                "authenticated": False,
                "email": "",
                "storage": "none",
                "error": "",
            }

            controller = ctl.MonitorController(log_path=csv_path, backend=backend)
            st = controller.refresh_account()
            self.assertTrue(st["auth"]["authenticated"])
            h100_card = next(c for c in st["cards"] if c["id"] == "H100")
            a100_card = next(c for c in st["cards"] if c["id"] == "A100")
            self.assertFalse(h100_card["eligible"])
            self.assertTrue(a100_card["eligible"])

            # Probe mode stops runtime immediately
            controller.trigger_probe(targets=["A100"], mode="probe", timeout=30, notify=False)
            for _ in range(50):
                if not controller.get_state()["monitor"]["busy"]:
                    break
                time.sleep(0.02)
            backend.stop_runtime.assert_called_with("gpu-a100-s-1")
            self.assertIsNone(controller.get_state()["monitor"]["acquired_runtime"])

            # Grab mode keeps runtime and sets acquired_runtime
            backend.stop_runtime.reset_mock()
            controller.trigger_probe(targets=["A100"], mode="grab", timeout=30, notify=False)
            for _ in range(50):
                if not controller.get_state()["monitor"]["busy"]:
                    break
                time.sleep(0.02)
            backend.stop_runtime.assert_not_called()
            self.assertEqual(
                controller.get_state()["monitor"]["acquired_runtime"]["endpoint"],
                "gpu-a100-s-1",
            )

            # Timeout orphan detection in probe mode
            backend.stop_runtime.reset_mock()
            backend.allocate_runtime.return_value = {
                "status": "TIMEOUT",
                "endpoint": "",
                "browser_url": "",
                "detail": "timed out",
            }
            backend.list_sessions.side_effect = [
                {},
                {},
                {"gpu-a100-s-orphan": {"hardware": "A100", "endpoint": "gpu-a100-s-orphan"}},
                {},
            ]
            controller.trigger_probe(targets=["A100"], mode="probe", timeout=30, notify=False)
            for _ in range(50):
                if not controller.get_state()["monitor"]["busy"]:
                    break
                time.sleep(0.02)
            backend.stop_runtime.assert_called_with("gpu-a100-s-orphan")

            # Ephemeral HTTP server checks (bypassing proxy env vars)
            backend.list_sessions.side_effect = None
            backend.list_sessions.return_value = {}
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            handler = cm_server.make_handler(controller, cm_paths.get_static_dir())
            srv = cm_server.ReusableThreadingHTTPServer(("127.0.0.1", 0), handler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                with opener.open(f"{base}/") as r:
                    self.assertEqual(r.status, 200)
                with opener.open(f"{base}/static/app.js") as r:
                    self.assertEqual(r.status, 200)
                    self.assertIn("javascript", r.headers.get("Content-Type", ""))
                with opener.open(f"{base}/static/styles.css") as r:
                    self.assertEqual(r.status, 200)
                with opener.open(f"{base}/api/state") as r:
                    data = json.loads(r.read())
                    self.assertEqual(len(data["cards"]), 7)
                with opener.open(f"{base}/api/auth/status") as r:
                    self.assertTrue(json.loads(r.read())["authenticated"])

                # Path traversal rejected
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    opener.open(f"{base}/static/../server.py")
                self.assertIn(ctx.exception.code, (403, 404))

                # /api/open-url allowlist rejects non-Google URLs
                req_bad_url = urllib.request.Request(
                    f"{base}/api/open-url",
                    data=json.dumps({"url": "https://evil.example.com/phish"}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    opener.open(req_bad_url)
                self.assertEqual(ctx2.exception.code, 400)

                # /api/open-url accepts Colab URL
                req_good_url = urllib.request.Request(
                    f"{base}/api/open-url",
                    data=json.dumps({"url": "https://colab.research.google.com/notebooks/empty.ipynb"}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with patch.object(cm_server.webbrowser, "open", return_value=True):
                    with opener.open(req_good_url) as r:
                        self.assertTrue(json.loads(r.read())["opened"])

                # /api/monitor/start validates interval >= 30
                req_bad_int = urllib.request.Request(
                    f"{base}/api/monitor/start",
                    data=json.dumps({"targets": ["H100"], "mode": "probe", "interval": 10}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx3:
                    opener.open(req_bad_int)
                self.assertEqual(ctx3.exception.code, 400)

                # /api/auth/start, /api/auth/complete, /api/auth/logout
                req_auth_start = urllib.request.Request(
                    f"{base}/api/auth/start",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req_auth_start) as r:
                    self.assertIn("accounts.google.com", json.loads(r.read())["auth_url"])

                req_auth_comp = urllib.request.Request(
                    f"{base}/api/auth/complete",
                    data=json.dumps({"code": "4/0Aabc"}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req_auth_comp) as r:
                    self.assertTrue(json.loads(r.read())["ok"])

                req_logout = urllib.request.Request(
                    f"{base}/api/auth/logout",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req_logout) as r:
                    self.assertFalse(json.loads(r.read())["auth"]["authenticated"])
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
