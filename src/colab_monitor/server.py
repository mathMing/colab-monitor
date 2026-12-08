"""Local HTTP server for the cross-platform Colab availability monitor."""

from __future__ import annotations

import json
import mimetypes
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from colab_monitor.colab_backend import parse_targets
from colab_monitor.controller import MonitorController

ALLOWED_EXTERNAL_HOSTS = frozenset(
    {
        "colab.research.google.com",
        "accounts.google.com",
    }
)


def is_allowed_external_url(url: str) -> bool:
    """Validate that an external URL uses HTTPS on an expected Google domain."""
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False
    return (
        parsed.scheme == "https"
        and (parsed.hostname or "").lower() in ALLOWED_EXTERNAL_HOSTS
    )


def make_handler(controller: MonitorController, static_dir: Path):
    """Build an HTTP request handler bound to the given controller and static dir."""
    resolved_static = static_dir.resolve()

    class DashboardHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status_code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, file_path: Path) -> None:
            if not file_path.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "File not found"})
                return
            mime, _ = mimetypes.guess_type(str(file_path))
            content_type = mime or "application/octet-stream"
            if content_type.startswith("text/") or content_type == "application/javascript":
                content_type += "; charset=utf-8"
            data = file_path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self) -> dict[str, Any]:
            length_raw = self.headers.get("Content-Length", "0")
            try:
                length = int(length_raw)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length header") from exc
            if length <= 0:
                return {}
            if length > 1024 * 64:
                raise ValueError("Request body too large")
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/":
                self._send_file(resolved_static / "index.html")
                return

            if path.startswith("/static/"):
                rel = unquote(path[len("/static/") :])
                if not rel or ".." in rel.split("/"):
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Invalid path"})
                    return
                candidate = (resolved_static / rel).resolve()
                try:
                    candidate.relative_to(resolved_static)
                except ValueError:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden path"})
                    return
                self._send_file(candidate)
                return

            if path == "/api/state":
                self._send_json(HTTPStatus.OK, controller.get_state())
                return

            if path == "/api/auth/status":
                self._send_json(HTTPStatus.OK, controller.get_auth_status())
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            try:
                body = self._read_json_body()
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"请求参数格式错误: {exc}"})
                return

            if path == "/api/refresh":
                self._send_json(HTTPStatus.OK, controller.refresh_account())
                return

            if path == "/api/auth/start":
                open_browser = bool(body.get("open_browser", False))
                try:
                    res = controller.start_oauth_login(open_browser=open_browser)
                    self._send_json(HTTPStatus.OK, res)
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return

            if path == "/api/auth/complete":
                code = str(body.get("code", "")).strip()
                try:
                    res = controller.complete_oauth_login(code)
                    self._send_json(HTTPStatus.OK, res)
                except (ValueError, RuntimeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return

            if path == "/api/auth/logout":
                self._send_json(HTTPStatus.OK, controller.logout())
                return

            if path == "/api/open-url":
                url = str(body.get("url", "")).strip()
                if not is_allowed_external_url(url):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "仅允许打开 https://colab.research.google.com 或 https://accounts.google.com 链接"},
                    )
                    return
                opened = False
                try:
                    opened = bool(webbrowser.open(url))
                except Exception:
                    opened = False
                self._send_json(HTTPStatus.OK, {"ok": True, "opened": opened, "url": url})
                return

            if path == "/api/monitor/stop":
                self._send_json(HTTPStatus.OK, controller.stop_monitor())
                return

            if path == "/api/monitor/start":
                try:
                    raw_targets = body.get("targets", ["H100", "A100", "G4"])
                    if isinstance(raw_targets, list):
                        targets = parse_targets(",".join(str(x) for x in raw_targets))
                    else:
                        targets = parse_targets(str(raw_targets))

                    mode = str(body.get("mode", "probe")).strip().lower()
                    if mode not in ("probe", "grab"):
                        raise ValueError("mode 必须是 probe 或 grab")

                    interval = int(body.get("interval", 300))
                    if interval < 30:
                        raise ValueError("轮询间隔不能低于 30 秒")

                    timeout = int(body.get("timeout", 45))
                    if timeout < 10 or timeout > 300:
                        raise ValueError("超时时间需在 10 到 300 秒之间")

                    min_cu = float(body.get("min_cu", 10.0))
                    if min_cu < 0:
                        raise ValueError("min_cu 不能为负数")

                    high_mem = bool(body.get("high_mem", False))
                    notify = bool(body.get("notify", True))
                except (ValueError, TypeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return

                try:
                    state = controller.start_monitor(
                        targets=targets,
                        mode=mode,
                        interval=interval,
                        timeout=timeout,
                        min_cu=min_cu,
                        high_mem=high_mem,
                        notify=notify,
                    )
                    self._send_json(HTTPStatus.OK, state)
                except PermissionError as exc:
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": str(exc)})
                except RuntimeError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                return

            if path == "/api/probe":
                try:
                    raw_targets = body.get("targets", ["H100", "A100", "G4"])
                    if isinstance(raw_targets, list):
                        targets = parse_targets(",".join(str(x) for x in raw_targets))
                    else:
                        targets = parse_targets(str(raw_targets))

                    mode = str(body.get("mode", "probe")).strip().lower()
                    if mode not in ("probe", "grab"):
                        raise ValueError("mode 必须是 probe 或 grab")

                    timeout = int(body.get("timeout", 45))
                    if timeout < 10 or timeout > 300:
                        raise ValueError("超时时间需在 10 到 300 秒之间")

                    high_mem = bool(body.get("high_mem", False))
                    notify = bool(body.get("notify", True))
                except (ValueError, TypeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return

                try:
                    state = controller.trigger_probe(
                        targets=targets,
                        mode=mode,
                        timeout=timeout,
                        high_mem=high_mem,
                        notify=notify,
                    )
                    self._send_json(HTTPStatus.ACCEPTED, state)
                except PermissionError as exc:
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": str(exc)})
                except RuntimeError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                return

            if path == "/api/session/stop":
                identifier = str(body.get("identifier", "")).strip()
                if not identifier:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "缺少 identifier 参数"})
                    return
                res = controller.stop_active_session(identifier)
                self._send_json(HTTPStatus.OK, res)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    return DashboardHandler


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
