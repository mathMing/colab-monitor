"""Cross-platform terminal CLI monitor backed directly by ColabBackend."""

from __future__ import annotations

import argparse
import datetime as dt
import random
import signal
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from colab_monitor import APP_NAME, __version__
from colab_monitor.colab_backend import (
    MULTI_SHAPE_TARGETS,
    SINGLE_SHAPE_TARGETS,
    AuthenticationRequiredError,
    ColabBackend,
    parse_targets,
    summarize_detail,
)
from colab_monitor.controller import append_csv_row
from colab_monitor.notify import notify_desktop
from colab_monitor.paths import default_log_path


def _handle_signal(signum: int, _frame: Any) -> None:
    raise KeyboardInterrupt(f"Received signal {signum}")


def _print_summary(
    stats: dict[str, dict[str, int]],
    targets: list[str],
    log_path: Path,
    dry_run: bool,
) -> None:
    print("\n--- Colab Monitor Summary ---")
    if not stats:
        print("No probes recorded.")
    else:
        header = (
            f"{'Target':<8} {'Attempts':>8} {'Avail':>6} "
            f"{'503':>6} {'Timeout':>8} {'412':>6} {'Other':>6}"
        )
        print(header)
        print("-" * len(header))
        for target in targets:
            counts = stats.get(target, {})
            attempts = sum(counts.values())
            avail = counts.get("AVAILABLE", 0) + counts.get("AVAILABLE_AFTER_TIMEOUT", 0)
            c503 = counts.get("UNAVAILABLE_503", 0)
            cto = counts.get("TIMEOUT", 0)
            c412 = counts.get("LIMIT_412", 0)
            other = attempts - avail - c503 - cto - c412
            print(
                f"{target:<8} {attempts:>8} {avail:>6} "
                f"{c503:>6} {cto:>8} {c412:>6} {other:>6}"
            )
    if not dry_run:
        print(f"CSV log: {log_path}")
    print("-----------------------------", flush=True)


def interactive_login(backend: ColabBackend) -> int:
    """Run terminal interactive OAuth2 login."""
    info = backend.start_oauth_login(open_browser=True)
    print("\n请在浏览器中打开以下链接并授权 Google 账号:\n")
    print("  " + info["auth_url"] + "\n")
    code = input("输入授权码 (Authorization code): ").strip()
    auth_status = backend.complete_oauth_login(code)
    print(f"[ok] 登录成功: {auth_status.get('email') or '已授权'} (存储方式: {auth_status.get('storage')})")
    return 0


def run_monitor(args: argparse.Namespace) -> int:
    backend = ColabBackend()
    if args.login:
        return interactive_login(backend)
    if args.logout:
        backend.logout()
        print("[ok] 已清除本地 Google 登录凭证。")
        return 0

    targets = parse_targets(args.targets)
    log_path = Path(args.log_file)
    max_rounds = 1 if args.once else args.max_rounds

    interval = args.interval
    if interval < 30:
        print(
            f"[warn] --interval {interval}s is below the 30s safety floor; clamping to 30s.",
            file=sys.stderr,
        )
        interval = 30

    if args.high_mem:
        omitted = [t for t in targets if t in SINGLE_SHAPE_TARGETS]
        if omitted:
            print(
                f"[info] --high-mem applies only to {', '.join(sorted(MULTI_SHAPE_TARGETS))}; "
                f"omitted for single-shape targets: {', '.join(omitted)}."
            )

    auth_status = backend.get_auth_status(fetch_profile=True)
    if not auth_status.get("authenticated"):
        print(
            "[auth-error] 尚未登录 Google 账号。请运行 `colab-monitor-cli --login` 或启动桌面端 `colab-monitor` 登录。",
            file=sys.stderr,
        )
        return 2

    print(
        f"[start] user={auth_status.get('email') or 'authenticated'} mode={args.mode} "
        f"targets={','.join(targets)} interval={interval}s timeout={args.timeout}s min_cu={args.min_cu}",
        flush=True,
    )

    stats: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    round_num = 0

    try:
        while True:
            round_num += 1
            now = dt.datetime.now()
            print(f"\n[round {round_num}] {now.strftime('%Y-%m-%d %H:%M:%S')}", flush=True)

            try:
                usage = backend.get_usage()
                baseline_sessions = backend.list_sessions()
            except AuthenticationRequiredError as exc:
                print(f"[auth-error] {exc}", file=sys.stderr)
                return 2

            balance_cu = usage["balance_cu"]
            active_sessions = usage["active_sessions"]
            print(
                f"[usage] balance={balance_cu:.2f} CU | rate={usage['usage_rate']:.2f} CU/hr | "
                f"active={active_sessions}",
                flush=True,
            )
            if balance_cu < args.min_cu:
                print(f"[stop] Balance {balance_cu:.2f} < --min-cu {args.min_cu:.2f}. Exiting.")
                return 0

            if args.dry_run:
                print(f"[dry-run] Targets: {', '.join(targets)} (no VMs allocated)")
                if max_rounds and round_num >= max_rounds:
                    break
            else:
                for idx, target in enumerate(targets):
                    before_sessions = (
                        baseline_sessions if idx == 0 else backend.list_sessions()
                    )
                    now_probe = dt.datetime.now()
                    t0 = time.monotonic()
                    alloc = backend.allocate_runtime(
                        target, high_mem=args.high_mem, timeout=float(args.timeout)
                    )
                    duration = round(time.monotonic() - t0, 2)
                    status = alloc["status"]
                    endpoint = alloc.get("endpoint") or ""
                    detail = alloc.get("detail") or ""

                    if status == "AUTH_ERROR":
                        stats[target][status] += 1
                        append_csv_row(
                            log_path,
                            {
                                "timestamp": now_probe.isoformat(timespec="seconds"),
                                "local_hour": now_probe.hour,
                                "mode": args.mode,
                                "target": target,
                                "status": status,
                                "duration_sec": duration,
                                "session_or_endpoint": "",
                                "balance_cu": balance_cu,
                                "active_sessions": active_sessions,
                                "detail": detail,
                            },
                        )
                        print("[auth-error] 登录凭证已失效，请重新运行 --login。", file=sys.stderr)
                        return 2

                    if status == "AVAILABLE":
                        stats[target][status] += 1
                        append_csv_row(
                            log_path,
                            {
                                "timestamp": now_probe.isoformat(timespec="seconds"),
                                "local_hour": now_probe.hour,
                                "mode": args.mode,
                                "target": target,
                                "status": status,
                                "duration_sec": duration,
                                "session_or_endpoint": endpoint,
                                "balance_cu": balance_cu,
                                "active_sessions": active_sessions,
                                "detail": detail,
                            },
                        )
                        if args.mode == "grab":
                            print(f"[SUCCESS] {target} ready: {endpoint}")
                            print(f"Browser URL: {alloc.get('browser_url')}")
                            if not args.no_notify:
                                notify_desktop(f"Colab {target} Available!", f"Runtime {endpoint} ready.")
                            return 0
                        stopped, stop_out = backend.stop_runtime(endpoint)
                        print(f"[probe] {target} AVAILABLE ({duration}s); released={stopped} {summarize_detail(stop_out)}")
                    else:
                        orphan_endpoint = ""
                        if status in ("TIMEOUT", "UNAVAILABLE_503"):
                            after_sessions = backend.list_sessions()
                            for ep in sorted(set(after_sessions) - set(before_sessions)):
                                if (after_sessions[ep].get("hardware") or "").upper() == target:
                                    orphan_endpoint = ep
                                    break
                        if orphan_endpoint:
                            status = "AVAILABLE_AFTER_TIMEOUT"
                            stats[target][status] += 1
                            append_csv_row(
                                log_path,
                                {
                                    "timestamp": now_probe.isoformat(timespec="seconds"),
                                    "local_hour": now_probe.hour,
                                    "mode": args.mode,
                                    "target": target,
                                    "status": status,
                                    "duration_sec": duration,
                                    "session_or_endpoint": orphan_endpoint,
                                    "balance_cu": balance_cu,
                                    "active_sessions": active_sessions,
                                    "detail": f"Detected {orphan_endpoint} after {detail}",
                                },
                            )
                            if args.mode == "grab":
                                print(f"[SUCCESS] {target} ready after timeout: {orphan_endpoint}")
                                if not args.no_notify:
                                    notify_desktop(f"Colab {target} Available!", f"Runtime {orphan_endpoint} ready.")
                                return 0
                            stopped, _ = backend.stop_runtime(orphan_endpoint)
                            print(f"[probe] {target} {status} ({orphan_endpoint}); released={stopped}")
                        else:
                            stats[target][status] += 1
                            append_csv_row(
                                log_path,
                                {
                                    "timestamp": now_probe.isoformat(timespec="seconds"),
                                    "local_hour": now_probe.hour,
                                    "mode": args.mode,
                                    "target": target,
                                    "status": status,
                                    "duration_sec": duration,
                                    "session_or_endpoint": "",
                                    "balance_cu": balance_cu,
                                    "active_sessions": active_sessions,
                                    "detail": detail,
                                },
                            )
                            print(f"[result] {target}: {status} ({duration}s) - {detail}")

                    if idx < len(targets) - 1 and args.gap > 0:
                        time.sleep(args.gap)

                if max_rounds and round_num >= max_rounds:
                    break

            sleep_sec = interval + random.uniform(0, max(0.0, float(args.jitter)))
            print(f"[sleep] Waiting {sleep_sec:.1f}s...", flush=True)
            time.sleep(sleep_sec)
    except KeyboardInterrupt:
        print("\n[exit] Interrupted by user.")
    finally:
        if not args.login and not args.logout:
            _print_summary(stats, targets, log_path, dry_run=args.dry_run)

    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=f"{APP_NAME} CLI ({__version__}) — Cross-platform Colab GPU/TPU monitor"
    )
    parser.add_argument("--login", action="store_true", help="登录 Google 账号")
    parser.add_argument("--logout", action="store_true", help="清除本地登录凭证")
    parser.add_argument("--targets", default="H100,A100,G4")
    parser.add_argument("--mode", choices=["grab", "probe"], default="grab")
    parser.add_argument("--interval", type=int, default=300)
    parser.add_argument("--jitter", type=int, default=15)
    parser.add_argument("--gap", type=int, default=5)
    parser.add_argument("--timeout", type=int, default=45)
    parser.add_argument("--high-mem", action="store_true")
    parser.add_argument("--min-cu", type=float, default=10.0)
    parser.add_argument("--max-rounds", type=int, default=0)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--log-file", default=str(default_log_path()))
    parser.add_argument("--no-notify", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        parse_targets(args.targets)
    except ValueError as exc:
        parser.error(str(exc))
    return run_monitor(args)


if __name__ == "__main__":
    sys.exit(main())
