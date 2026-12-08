"""Thread-safe monitor controller managing Colab probes, CSV history, and auth."""

from __future__ import annotations

import csv
import datetime as dt
import platform
import random
import sys
import threading
import time
from pathlib import Path
from typing import Any

from colab_monitor import __version__
from colab_monitor.colab_backend import (
    AuthenticationRequiredError,
    ColabBackend,
    build_colab_browser_url,
    summarize_detail,
)
from colab_monitor.notify import notify_desktop
from colab_monitor.paths import default_log_path

CSV_HEADER = [
    "timestamp",
    "local_hour",
    "mode",
    "target",
    "status",
    "duration_sec",
    "session_or_endpoint",
    "balance_cu",
    "active_sessions",
    "detail",
]

ACCELERATOR_CATALOG: list[dict[str, Any]] = [
    {
        "id": "H100",
        "kind": "GPU",
        "vram": "80 GB VRAM",
        "multi_shape": False,
        "note": "仅 Pro+ 档位可用，单规格内存",
    },
    {
        "id": "A100",
        "kind": "GPU",
        "vram": "40 / 80 GB VRAM",
        "multi_shape": True,
        "note": "支持 --high-mem 申请 80 GB",
    },
    {
        "id": "G4",
        "kind": "GPU",
        "vram": "96 GB VRAM (RTX PRO 6000)",
        "multi_shape": False,
        "note": "单规格大显存 Blackwell GPU",
    },
    {
        "id": "L4",
        "kind": "GPU",
        "vram": "24 GB VRAM",
        "multi_shape": False,
        "note": "中端主力卡，库存相对充裕",
    },
    {
        "id": "T4",
        "kind": "GPU",
        "vram": "16 GB VRAM",
        "multi_shape": True,
        "note": "入门卡，支持 --high-mem",
    },
    {
        "id": "V6E1",
        "kind": "TPU",
        "vram": "32 GB HBM · 176 GB RAM",
        "multi_shape": False,
        "note": "Trillium 单芯片 TPU (JAX / Flax)",
    },
    {
        "id": "V5E1",
        "kind": "TPU",
        "vram": "16 GB HBM · 47 GB RAM",
        "multi_shape": False,
        "note": "v5 lite 单芯片 TPU (JAX / Flax)",
    },
]

AVAILABLE_STATUSES = frozenset({"AVAILABLE", "AVAILABLE_AFTER_TIMEOUT"})


def append_csv_row(log_path: Path, row: dict[str, Any]) -> None:
    """Append a single probe record to the CSV log and flush immediately."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not log_path.exists() or log_path.stat().st_size == 0
    with log_path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_HEADER)
        if write_header:
            writer.writeheader()
        writer.writerow({k: row.get(k, "") for k in CSV_HEADER})
        fh.flush()


def read_csv_history(log_path: Path) -> list[dict[str, Any]]:
    """Read probe history rows from the CSV log."""
    if not log_path.is_file() or log_path.stat().st_size == 0:
        return []

    rows: list[dict[str, Any]] = []
    try:
        with log_path.open("r", newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            for raw in reader:
                target = (raw.get("target") or "").strip().upper()
                status = (raw.get("status") or "").strip()
                if not target or not status:
                    continue
                try:
                    local_hour = int(raw.get("local_hour", ""))
                except ValueError:
                    local_hour = -1
                try:
                    duration_sec: float | None = float(raw.get("duration_sec", ""))
                except ValueError:
                    duration_sec = None
                try:
                    balance_cu: float | None = float(raw.get("balance_cu", ""))
                except ValueError:
                    balance_cu = None
                try:
                    active_sessions: int | None = int(raw.get("active_sessions", ""))
                except ValueError:
                    active_sessions = None

                rows.append(
                    {
                        "timestamp": (raw.get("timestamp") or "").strip(),
                        "local_hour": local_hour,
                        "mode": (raw.get("mode") or "").strip(),
                        "target": target,
                        "status": status,
                        "duration_sec": duration_sec,
                        "session_or_endpoint": (raw.get("session_or_endpoint") or "").strip(),
                        "balance_cu": balance_cu,
                        "active_sessions": active_sessions,
                        "detail": (raw.get("detail") or "").strip(),
                    }
                )
    except OSError:
        return []
    return rows


def aggregate_history(
    rows: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Compute per-accelerator stats and a target x 24-hour heatmap matrix."""
    card_stats: dict[str, dict[str, Any]] = {}
    hour_buckets: dict[str, list[dict[str, Any]]] = {}

    for meta in ACCELERATOR_CATALOG:
        tid = meta["id"]
        card_stats[tid] = {
            "attempts": 0,
            "available_hits": 0,
            "hit_rate": None,
            "latest_status": "UNKNOWN",
            "latest_timestamp": "",
            "latest_duration_sec": None,
            "latest_detail": "",
            "latest_session": "",
        }
        hour_buckets[tid] = [
            {
                "hour": h,
                "attempts": 0,
                "available": 0,
                "rate": None,
                "avg_duration": None,
                "_dur_sum": 0.0,
                "_dur_cnt": 0,
            }
            for h in range(24)
        ]

    for row in rows:
        tid = row["target"]
        if tid not in card_stats:
            continue
        is_avail = row["status"] in AVAILABLE_STATUSES
        st = card_stats[tid]
        st["attempts"] += 1
        if is_avail:
            st["available_hits"] += 1
        st["latest_status"] = row["status"]
        st["latest_timestamp"] = row["timestamp"]
        st["latest_duration_sec"] = row["duration_sec"]
        st["latest_detail"] = row["detail"]
        st["latest_session"] = row["session_or_endpoint"]

        hour = row["local_hour"]
        if 0 <= hour <= 23:
            cell = hour_buckets[tid][hour]
            cell["attempts"] += 1
            if is_avail:
                cell["available"] += 1
            if row["duration_sec"] is not None:
                cell["_dur_sum"] += row["duration_sec"]
                cell["_dur_cnt"] += 1

    for st in card_stats.values():
        if st["attempts"] > 0:
            st["hit_rate"] = round(st["available_hits"] / st["attempts"] * 100, 1)

    heatmap: dict[str, list[dict[str, Any]]] = {}
    for tid, cells in hour_buckets.items():
        clean_cells: list[dict[str, Any]] = []
        for cell in cells:
            att = cell["attempts"]
            avail = cell["available"]
            dur_cnt = cell["_dur_cnt"]
            clean_cells.append(
                {
                    "hour": cell["hour"],
                    "attempts": att,
                    "available": avail,
                    "rate": round(avail / att * 100, 1) if att > 0 else None,
                    "avg_duration": round(cell["_dur_sum"] / dur_cnt, 1) if dur_cnt > 0 else None,
                }
            )
        heatmap[tid] = clean_cells

    return card_stats, heatmap


def _platform_label() -> str:
    if sys.platform == "darwin":
        return "macOS"
    if sys.platform == "win32":
        return "Windows"
    return "Linux"


class MonitorController:
    """Thread-safe controller coordinating ColabBackend probes, CSV logs, and UI state."""

    def __init__(
        self,
        log_path: Path | None = None,
        backend: ColabBackend | None = None,
    ):
        self.log_path = log_path or default_log_path()
        self.backend = backend or ColabBackend()
        self._state_lock = threading.RLock()
        self._probe_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None

        self._auth: dict[str, Any] = {
            "authenticated": False,
            "email": "",
            "storage": "none",
            "error": "",
        }
        self._account: dict[str, Any] = {
            "balance_cu": None,
            "usage_rate": None,
            "active_sessions": None,
            "eligible_gpus": [],
            "eligible_tpus": [],
            "last_checked": "",
            "error": "",
        }
        self._sessions: list[dict[str, Any]] = []
        self._monitor: dict[str, Any] = {
            "running": False,
            "busy": False,
            "mode": "probe",
            "targets": ["H100", "A100", "G4"],
            "interval": 300,
            "timeout": 45,
            "min_cu": 10.0,
            "high_mem": False,
            "notify": True,
            "current_target": "",
            "round": 0,
            "next_run_at": None,
            "last_error": "",
            "acquired_runtime": None,
        }

    def get_auth_status(self, *, fetch_profile: bool = True) -> dict[str, Any]:
        """Refresh and return authentication status."""
        auth_state = self.backend.get_auth_status(fetch_profile=fetch_profile)
        with self._state_lock:
            self._auth = dict(auth_state)
        return auth_state

    def start_oauth_login(self, *, open_browser: bool = False) -> dict[str, str]:
        return self.backend.start_oauth_login(open_browser=open_browser)

    def complete_oauth_login(self, code: str) -> dict[str, Any]:
        auth_state = self.backend.complete_oauth_login(code)
        with self._state_lock:
            self._auth = dict(auth_state)
            self._monitor["last_error"] = ""
        state = self.refresh_account()
        return {"ok": True, "auth": auth_state, "state": state}

    def logout(self) -> dict[str, Any]:
        self.stop_monitor()
        auth_state = self.backend.logout()
        with self._state_lock:
            self._auth = dict(auth_state)
            self._account = {
                "balance_cu": None,
                "usage_rate": None,
                "active_sessions": None,
                "eligible_gpus": [],
                "eligible_tpus": [],
                "last_checked": "",
                "error": "",
            }
            self._sessions = []
            self._monitor["last_error"] = ""
            self._monitor["acquired_runtime"] = None
        return {"ok": True, "auth": auth_state, "state": self.get_state()}

    def refresh_account(self) -> dict[str, Any]:
        """Run read-only auth check, usage query, and active session listing."""
        now_iso = dt.datetime.now().isoformat(timespec="seconds")
        auth_state = self.backend.get_auth_status(fetch_profile=True)

        if not auth_state.get("authenticated"):
            with self._state_lock:
                self._auth = dict(auth_state)
                self._account = {
                    "balance_cu": None,
                    "usage_rate": None,
                    "active_sessions": None,
                    "eligible_gpus": [],
                    "eligible_tpus": [],
                    "last_checked": now_iso,
                    "error": auth_state.get("error") or "",
                }
                self._sessions = []
            return self.get_state()

        error_msg = ""
        usage_info: dict[str, Any] = {
            "balance_cu": None,
            "usage_rate": None,
            "active_sessions": None,
            "eligible_gpus": [],
            "eligible_tpus": [],
        }
        sessions_list: list[dict[str, Any]] = []

        try:
            usage_info = self.backend.get_usage()
        except AuthenticationRequiredError as exc:
            error_msg = str(exc)
            auth_state["authenticated"] = False
            auth_state["error"] = error_msg
        except Exception as exc:
            error_msg = summarize_detail(f"查询用量失败: {exc}")

        if auth_state.get("authenticated"):
            try:
                raw_sessions = self.backend.list_sessions()
                sessions_list = list(raw_sessions.values())
            except AuthenticationRequiredError as exc:
                error_msg = str(exc)
                auth_state["authenticated"] = False
                auth_state["error"] = error_msg
            except Exception as exc:
                if not error_msg:
                    error_msg = summarize_detail(f"查询会话失败: {exc}")

        with self._state_lock:
            self._auth = dict(auth_state)
            self._account = {
                "balance_cu": usage_info.get("balance_cu"),
                "usage_rate": usage_info.get("usage_rate"),
                "active_sessions": usage_info.get("active_sessions"),
                "eligible_gpus": list(usage_info.get("eligible_gpus") or []),
                "eligible_tpus": list(usage_info.get("eligible_tpus") or []),
                "last_checked": now_iso,
                "error": error_msg,
            }
            self._sessions = sessions_list

        return self.get_state()

    def get_state(self) -> dict[str, Any]:
        """Return a consistent JSON-serializable dashboard snapshot."""
        now = dt.datetime.now()
        rows = read_csv_history(self.log_path)
        card_stats, heatmap = aggregate_history(rows)

        with self._state_lock:
            auth_copy = dict(self._auth)
            account_copy = dict(self._account)
            account_copy["eligible_gpus"] = list(self._account.get("eligible_gpus") or [])
            account_copy["eligible_tpus"] = list(self._account.get("eligible_tpus") or [])
            sessions_copy = [dict(s) for s in self._sessions]
            monitor_copy = dict(self._monitor)
            monitor_copy["targets"] = list(self._monitor["targets"])
            if self._monitor["acquired_runtime"]:
                monitor_copy["acquired_runtime"] = dict(self._monitor["acquired_runtime"])

        eligible_gpus = set(account_copy["eligible_gpus"])
        eligible_tpus = set(account_copy["eligible_tpus"])
        has_eligibility = bool(eligible_gpus or eligible_tpus)

        cards: list[dict[str, Any]] = []
        current_target = monitor_copy["current_target"]
        for meta in ACCELERATOR_CATALOG:
            tid = meta["id"]
            st = dict(card_stats[tid])
            active_count = sum(
                1 for s in sessions_copy if (s.get("hardware") or "").upper() == tid
            )
            eligible: bool | None = None
            if has_eligibility:
                if meta["kind"] == "TPU":
                    eligible = tid in eligible_tpus
                else:
                    eligible = tid in eligible_gpus
            st["probing"] = bool(monitor_copy["busy"] and current_target == tid)
            st["active_on_account"] = active_count
            st["eligible"] = eligible
            cards.append({**meta, **st})

        history_desc = list(reversed(rows[-100:]))

        return {
            "server_time": now.isoformat(timespec="seconds"),
            "local_hour": now.hour,
            "platform": {
                "os": _platform_label(),
                "sys_platform": sys.platform,
                "arch": platform.machine(),
                "version": __version__,
            },
            "auth": auth_copy,
            "account": account_copy,
            "sessions": sessions_copy,
            "monitor": monitor_copy,
            "cards": cards,
            "heatmap": heatmap,
            "history": history_desc,
            "log_file": str(self.log_path),
        }

    def start_monitor(
        self,
        *,
        targets: list[str],
        mode: str = "probe",
        interval: int = 300,
        timeout: int = 45,
        min_cu: float = 10.0,
        high_mem: bool = False,
        notify: bool = True,
    ) -> dict[str, Any]:
        """Start background continuous polling."""
        with self._state_lock:
            if not self._auth.get("authenticated"):
                self.get_auth_status(fetch_profile=False)
                if not self._auth.get("authenticated"):
                    raise PermissionError("请先在右上角登录 Google 账号后再开始监控。")

            if self._worker and self._worker.is_alive():
                if self._monitor["running"]:
                    raise RuntimeError("自动监控已在运行中。")
                raise RuntimeError("当前有一轮探测正在进行，请稍后再启动。")

            self._stop_event.clear()
            self._monitor.update(
                {
                    "running": True,
                    "busy": False,
                    "mode": mode,
                    "targets": list(targets),
                    "interval": interval,
                    "timeout": timeout,
                    "min_cu": min_cu,
                    "high_mem": high_mem,
                    "notify": notify,
                    "current_target": "",
                    "round": 0,
                    "next_run_at": None,
                    "last_error": "",
                    "acquired_runtime": None,
                }
            )
            self._worker = threading.Thread(
                target=self._run_loop,
                args=(True,),
                daemon=True,
                name="colab-monitor-loop",
            )
            self._worker.start()

        return self.get_state()

    def stop_monitor(self) -> dict[str, Any]:
        """Request background polling to stop and interrupt any wait sleep."""
        self._stop_event.set()
        with self._state_lock:
            self._monitor["running"] = False
            self._monitor["next_run_at"] = None
        return self.get_state()

    def trigger_probe(
        self,
        *,
        targets: list[str],
        mode: str = "probe",
        timeout: int = 45,
        high_mem: bool = False,
        notify: bool = True,
    ) -> dict[str, Any]:
        """Trigger a single non-looping probe round in a background thread."""
        with self._state_lock:
            if not self._auth.get("authenticated"):
                self.get_auth_status(fetch_profile=False)
                if not self._auth.get("authenticated"):
                    raise PermissionError("请先在右上角登录 Google 账号后再探测。")

            if self._worker and self._worker.is_alive():
                raise RuntimeError("已有探测任务或自动监控正在执行中，请等待当前探测结束。")

            self._stop_event.clear()
            self._monitor.update(
                {
                    "running": False,
                    "busy": True,
                    "mode": mode,
                    "targets": list(targets),
                    "timeout": timeout,
                    "high_mem": high_mem,
                    "notify": notify,
                    "current_target": "",
                    "next_run_at": None,
                    "last_error": "",
                    "acquired_runtime": None
                    if mode == "grab"
                    else self._monitor["acquired_runtime"],
                }
            )
            self._worker = threading.Thread(
                target=self._run_loop,
                args=(False,),
                daemon=True,
                name="colab-single-probe",
            )
            self._worker.start()

        return self.get_state()

    def stop_active_session(self, identifier: str) -> dict[str, Any]:
        """Stop an active Colab runtime session by endpoint and refresh state."""
        ok, out = self.backend.stop_runtime(identifier)
        with self._state_lock:
            acq = self._monitor.get("acquired_runtime")
            if ok and acq and (
                acq.get("identifier") == identifier or acq.get("endpoint") == identifier
            ):
                self._monitor["acquired_runtime"] = None
        state = self.refresh_account()
        return {"ok": ok, "output": out, "state": state}

    def _run_loop(self, continuous: bool) -> None:
        """Worker loop executing one or more probe rounds."""
        try:
            while not self._stop_event.is_set():
                with self._state_lock:
                    self._monitor["busy"] = True
                    self._monitor["round"] += 1
                    self._monitor["next_run_at"] = None
                    targets = list(self._monitor["targets"])
                    mode = str(self._monitor["mode"])
                    timeout = int(self._monitor["timeout"])
                    min_cu = float(self._monitor["min_cu"])
                    high_mem = bool(self._monitor["high_mem"])
                    notify = bool(self._monitor["notify"])
                    interval = int(self._monitor["interval"])

                should_continue = self._execute_round(
                    targets=targets,
                    mode=mode,
                    timeout=timeout,
                    min_cu=min_cu,
                    high_mem=high_mem,
                    notify=notify,
                )

                with self._state_lock:
                    self._monitor["busy"] = False
                    self._monitor["current_target"] = ""

                if not continuous or not should_continue or self._stop_event.is_set():
                    break

                jitter_sec = random.uniform(0, 10)
                sleep_sec = max(30.0, float(interval) + jitter_sec)
                next_at = (
                    dt.datetime.now() + dt.timedelta(seconds=sleep_sec)
                ).isoformat(timespec="seconds")
                with self._state_lock:
                    self._monitor["next_run_at"] = next_at

                if self._stop_event.wait(timeout=sleep_sec):
                    break
        finally:
            with self._state_lock:
                self._monitor["running"] = False
                self._monitor["busy"] = False
                self._monitor["current_target"] = ""
                self._monitor["next_run_at"] = None

    def _execute_round(
        self,
        *,
        targets: list[str],
        mode: str,
        timeout: int,
        min_cu: float,
        high_mem: bool,
        notify: bool,
    ) -> bool:
        """Execute one serialized probe round across targets."""
        with self._probe_lock:
            self.refresh_account()
            with self._state_lock:
                if not self._auth.get("authenticated"):
                    self._monitor["last_error"] = (
                        self._auth.get("error") or "Google 登录凭证已失效，请重新登录。"
                    )
                    return False
                balance_cu = self._account.get("balance_cu")
                active_sessions = self._account.get("active_sessions")

            if balance_cu is not None and balance_cu < min_cu:
                with self._state_lock:
                    self._monitor["last_error"] = (
                        f"剩余算力点 ({balance_cu:.2f} CU) 低于安全阈值 ({min_cu:.2f} CU)，已自动停止。"
                    )
                return False

            try:
                before_sessions = self.backend.list_sessions()
            except AuthenticationRequiredError as exc:
                with self._state_lock:
                    self._monitor["last_error"] = str(exc)
                return False

            for idx, target in enumerate(targets):
                if self._stop_event.is_set():
                    return False

                if idx > 0:
                    try:
                        before_sessions = self.backend.list_sessions()
                    except AuthenticationRequiredError as exc:
                        with self._state_lock:
                            self._monitor["last_error"] = str(exc)
                        return False

                with self._state_lock:
                    self._monitor["current_target"] = target

                now_probe = dt.datetime.now()
                t0 = time.monotonic()
                try:
                    alloc = self.backend.allocate_runtime(
                        target, high_mem=high_mem, timeout=float(timeout)
                    )
                except AuthenticationRequiredError as exc:
                    alloc = {
                        "status": "AUTH_ERROR",
                        "endpoint": "",
                        "browser_url": "",
                        "detail": str(exc),
                    }
                duration = round(time.monotonic() - t0, 2)
                status = alloc["status"]
                endpoint = alloc.get("endpoint") or ""
                browser_url = alloc.get("browser_url") or ""
                detail = alloc.get("detail") or ""

                if status == "AUTH_ERROR":
                    append_csv_row(
                        self.log_path,
                        {
                            "timestamp": now_probe.isoformat(timespec="seconds"),
                            "local_hour": now_probe.hour,
                            "mode": mode,
                            "target": target,
                            "status": status,
                            "duration_sec": duration,
                            "session_or_endpoint": "",
                            "balance_cu": balance_cu if balance_cu is not None else "",
                            "active_sessions": active_sessions if active_sessions is not None else "",
                            "detail": detail,
                        },
                    )
                    with self._state_lock:
                        self._monitor["last_error"] = (
                            "Google 登录凭证已过期或被拒绝，请在右上角重新登录。"
                        )
                    self.refresh_account()
                    return False

                if status == "AVAILABLE":
                    append_csv_row(
                        self.log_path,
                        {
                            "timestamp": now_probe.isoformat(timespec="seconds"),
                            "local_hour": now_probe.hour,
                            "mode": mode,
                            "target": target,
                            "status": status,
                            "duration_sec": duration,
                            "session_or_endpoint": endpoint,
                            "balance_cu": balance_cu if balance_cu is not None else "",
                            "active_sessions": active_sessions if active_sessions is not None else "",
                            "detail": detail,
                        },
                    )
                    if mode == "grab":
                        self._record_acquired(
                            target,
                            endpoint,
                            browser_url=browser_url,
                            notify=notify,
                        )
                        self.refresh_account()
                        return False
                    self.backend.stop_runtime(endpoint)
                    if notify:
                        notify_desktop(
                            f"Colab {target} 有空闲余量!",
                            f"probe 模式探测到 {target} 可用（已自动释放以节省算力点）。",
                        )
                else:
                    orphan_endpoint = ""
                    if status in ("TIMEOUT", "UNAVAILABLE_503"):
                        try:
                            after_sessions = self.backend.list_sessions()
                        except Exception:
                            after_sessions = {}
                        new_endpoints = set(after_sessions) - set(before_sessions)
                        for ep in sorted(new_endpoints):
                            info = after_sessions[ep]
                            if (info.get("hardware") or "").upper() == target:
                                orphan_endpoint = ep
                                break

                    if orphan_endpoint:
                        status = "AVAILABLE_AFTER_TIMEOUT"
                        append_csv_row(
                            self.log_path,
                            {
                                "timestamp": now_probe.isoformat(timespec="seconds"),
                                "local_hour": now_probe.hour,
                                "mode": mode,
                                "target": target,
                                "status": status,
                                "duration_sec": duration,
                                "session_or_endpoint": orphan_endpoint,
                                "balance_cu": balance_cu if balance_cu is not None else "",
                                "active_sessions": active_sessions if active_sessions is not None else "",
                                "detail": f"Detected {orphan_endpoint} after {detail}",
                            },
                        )
                        if mode == "grab":
                            self._record_acquired(
                                target,
                                orphan_endpoint,
                                browser_url=build_colab_browser_url(orphan_endpoint),
                                notify=notify,
                            )
                            self.refresh_account()
                            return False
                        self.backend.stop_runtime(orphan_endpoint)
                        if notify:
                            notify_desktop(
                                f"Colab {target} 有空闲余量!",
                                f"probe 模式检测到 {target} 延迟分配成功（已自动释放）。",
                            )
                    else:
                        append_csv_row(
                            self.log_path,
                            {
                                "timestamp": now_probe.isoformat(timespec="seconds"),
                                "local_hour": now_probe.hour,
                                "mode": mode,
                                "target": target,
                                "status": status,
                                "duration_sec": duration,
                                "session_or_endpoint": "",
                                "balance_cu": balance_cu if balance_cu is not None else "",
                                "active_sessions": active_sessions if active_sessions is not None else "",
                                "detail": detail,
                            },
                        )

                self.refresh_account()
                if idx < len(targets) - 1 and self._stop_event.wait(timeout=3):
                    return False

        return True

    def _record_acquired(
        self,
        target: str,
        endpoint: str,
        *,
        browser_url: str,
        notify: bool,
    ) -> None:
        """Store acquired runtime info and send desktop notification."""
        with self._state_lock:
            self._monitor["acquired_runtime"] = {
                "target": target,
                "identifier": endpoint,
                "endpoint": endpoint,
                "url": browser_url,
                "acquired_at": dt.datetime.now().isoformat(timespec="seconds"),
            }
        if notify:
            notify_desktop(
                f"成功抢到 Colab {target}!",
                f"实例 {endpoint} 已就绪并保留运行。",
            )
