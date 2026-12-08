"""Desktop (pywebview) and web entrypoint for Colab Monitor."""

from __future__ import annotations

import argparse
import json
import signal
import sys
import tempfile
import threading
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

import certifi

from colab_monitor import APP_NAME, __version__
from colab_monitor.colab_backend import ColabBackend, load_oauth_client_config
from colab_monitor.controller import MonitorController
from colab_monitor.paths import default_log_path, get_static_dir
from colab_monitor.server import ReusableThreadingHTTPServer, make_handler


def _safe_print(msg: str, *, err: bool = False) -> None:
    """Print only when the target stream exists (None in Windows --windowed apps)."""
    stream = sys.stderr if err else sys.stdout
    if stream is not None:
        print(msg, file=stream, flush=True)


def _run_smoke_test(smoke_file: Path | None = None) -> int:
    """Verify bundled resources, SSL certs, OAuth config, and local HTTP API."""
    static_dir = get_static_dir()
    for rel in ("index.html", "styles.css", "app.js"):
        asset = static_dir / rel
        if not asset.is_file():
            raise FileNotFoundError(f"Missing bundled static asset: {asset}")

    cert_path = Path(certifi.where())
    if not cert_path.is_file():
        raise FileNotFoundError(f"Missing certifi CA bundle: {cert_path}")

    oauth_cfg = load_oauth_client_config()
    if "installed" not in oauth_cfg and "web" not in oauth_cfg:
        raise ValueError("Invalid oauth_config.json structure")

    import keyring
    from colab_cli import auth as colab_auth

    keyring.get_keyring()

    orig_get_token = colab_auth._get_token_from_keyring
    colab_auth._get_token_from_keyring = lambda: None
    try:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            backend = ColabBackend(config_dir=tmp / "cfg")
            controller = MonitorController(log_path=tmp / "avail.csv", backend=backend)
            handler = make_handler(controller, static_dir)
            server = ReusableThreadingHTTPServer(("127.0.0.1", 0), handler)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                base = f"http://127.0.0.1:{port}"
                with opener.open(f"{base}/", timeout=5) as resp:
                    if resp.status != 200 or b"Colab" not in resp.read():
                        raise RuntimeError("Unexpected response from GET /")
                with opener.open(f"{base}/api/state", timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    if len(data.get("cards", [])) != 7:
                        raise RuntimeError("Unexpected /api/state cards payload")
                with opener.open(f"{base}/api/auth/status", timeout=5) as resp:
                    auth_data = json.loads(resp.read().decode("utf-8"))
                    if auth_data.get("authenticated") is not False:
                        raise RuntimeError("Unexpected /api/auth/status payload")
            finally:
                server.shutdown()
                server.server_close()
    finally:
        colab_auth._get_token_from_keyring = orig_get_token

    if smoke_file is not None:
        smoke_file.parent.mkdir(parents=True, exist_ok=True)
        smoke_file.write_text("SMOKE_TEST_OK\n", encoding="utf-8")

    _safe_print("SMOKE_TEST_OK")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Colab Monitor — 跨平台 Google Colab GPU/TPU 余量监控桌面软件"
    )
    parser.add_argument(
        "--web",
        action="store_true",
        help="在系统浏览器中运行（不启动桌面窗口）",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="本地服务监听地址 (默认: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="监听端口（桌面模式默认自动选择空闲端口，--web 模式默认 8765）",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="配合 --web 使用时，不自动打开系统浏览器",
    )
    parser.add_argument(
        "--log-file",
        default=None,
        help=f"历史记录 CSV 路径 (默认: {default_log_path()})",
    )
    parser.add_argument(
        "--autostart",
        action="store_true",
        help="启动后自动开始 probe 轮询",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{APP_NAME} {__version__}",
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help="运行打包资源与本地服务自检后退出",
    )
    parser.add_argument(
        "--smoke-test-file",
        default=None,
        help="自检通过后写入结果的文件路径（供 Windows 无控制台窗口进程验证）",
    )
    return parser


def _serve_web_blocking(server: ReusableThreadingHTTPServer, url: str, open_browser: bool) -> None:
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    _safe_print(f"[ready] {APP_NAME} web dashboard running at {url}")
    server.serve_forever()


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.smoke_test:
        smoke_path = Path(args.smoke_test_file) if args.smoke_test_file else None
        return _run_smoke_test(smoke_path)

    static_dir = get_static_dir()
    if not (static_dir / "index.html").is_file():
        _safe_print(f"[error] Missing static assets under {static_dir}", err=True)
        return 1

    log_path = Path(args.log_file) if args.log_file else default_log_path()
    controller = MonitorController(log_path=log_path)

    bind_port = args.port if args.port is not None else (8765 if args.web else 0)
    handler_cls = make_handler(controller, static_dir)
    server = ReusableThreadingHTTPServer((args.host, bind_port), handler_cls)
    actual_port = server.server_address[1]
    url = f"http://{args.host}:{actual_port}"

    def _init_account() -> None:
        controller.refresh_account()
        if args.autostart and controller.get_auth_status(fetch_profile=False).get("authenticated"):
            controller.start_monitor(targets=["H100", "A100", "G4"], mode="probe")

    threading.Thread(target=_init_account, daemon=True, name="colab-init").start()

    def _shutdown(_signum: int, _frame: Any) -> None:
        controller.stop_monitor()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    try:
        if args.web:
            _serve_web_blocking(server, url, open_browser=not args.no_browser)
            return 0

        server_thread = threading.Thread(
            target=server.serve_forever, daemon=True, name="colab-http-server"
        )
        server_thread.start()

        try:
            import webview

            webview.create_window(
                "Colab 算力余量监控台",
                url,
                width=1360,
                height=900,
                min_size=(980, 680),
            )
            webview.start()
            return 0
        except Exception as exc:
            _safe_print(
                f"[warn] 无法初始化桌面窗口 ({exc})，将改为本地网页模式运行: {url}",
                err=True,
            )
            if not args.no_browser:
                webbrowser.open(url)
            server_thread.join()
            return 0
    finally:
        controller.stop_monitor()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    sys.exit(main())
