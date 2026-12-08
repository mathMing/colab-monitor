#!/usr/bin/env python3
"""Monitor Google Colab accelerator availability and optionally grab a runtime."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

GPU_TARGETS = frozenset({"H100", "A100", "G4", "L4", "T4"})
TPU_TARGETS = frozenset({"V6E1", "V5E1"})
SUPPORTED_TARGETS = GPU_TARGETS | TPU_TARGETS
MULTI_SHAPE_TARGETS = frozenset({"A100", "T4"})
SINGLE_SHAPE_TARGETS = SUPPORTED_TARGETS - MULTI_SHAPE_TARGETS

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

_STOP_REQUESTED = False


def _handle_signal(signum: int, _frame: Any) -> None:
    """Request clean shutdown on SIGINT/SIGTERM."""
    global _STOP_REQUESTED
    _STOP_REQUESTED = True
    raise KeyboardInterrupt(f"Received signal {signum}")


def resolve_colab_bin() -> str:
    """Locate the `colab` CLI executable."""
    found = shutil.which("colab")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "colab"
    if fallback.is_file() and os.access(fallback, os.X_OK):
        return str(fallback)
    raise FileNotFoundError(
        f"Could not find `colab` CLI on PATH or at {fallback}."
    )


def parse_targets(raw: str) -> list[str]:
    """Parse and validate comma-separated accelerator targets in priority order."""
    targets: list[str] = []
    seen: set[str] = set()
    for item in raw.split(","):
        norm = item.strip().upper()
        if not norm:
            continue
        if norm not in SUPPORTED_TARGETS:
            supported = ", ".join(sorted(SUPPORTED_TARGETS))
            raise ValueError(f"Unsupported target {item!r}. Supported: {supported}")
        if norm not in seen:
            seen.add(norm)
            targets.append(norm)
    if not targets:
        raise ValueError("At least one target accelerator must be specified.")
    return targets


def parse_sessions(output: str) -> dict[str, dict[str, str]]:
    """Parse `colab sessions` output keyed by endpoint."""
    sessions: dict[str, dict[str, str]] = {}
    if not output or "No active sessions found" in output:
        return sessions

    pattern = re.compile(
        r"^\[(?P<name>[^\]]+)\]\s+(?P<endpoint>\S+)\s*\|\s*"
        r"Hardware:\s*(?P<hardware>[^|]+?)\s*\|\s*"
        r"Shape:\s*(?P<shape>[^|]+?)\s*\|\s*"
        r"Variant:\s*(?P<variant>\S+)"
        r"(?:\s*\|\s*Status:\s*(?P<status>\S+))?"
    )
    for raw_line in output.splitlines():
        line = raw_line.strip()
        match = pattern.match(line)
        if not match:
            continue
        endpoint = match.group("endpoint").strip()
        sessions[endpoint] = {
            "name": match.group("name").strip(),
            "endpoint": endpoint,
            "hardware": match.group("hardware").strip(),
            "shape": match.group("shape").strip(),
            "variant": match.group("variant").strip(),
            "status": (match.group("status") or "").strip(),
        }
    return sessions


def parse_usage(output: str) -> dict[str, float | int | None]:
    """Parse `colab usage` output into balance, rate, and active assignment count."""
    balance: float | None = None
    rate: float | None = None
    active: int | None = None

    bal_match = re.search(r"Current balance:\s*([0-9]+(?:\.[0-9]+)?)", output)
    if bal_match:
        balance = float(bal_match.group(1))

    rate_match = re.search(r"Usage rate:\s*([0-9]+(?:\.[0-9]+)?)", output)
    if rate_match:
        rate = float(rate_match.group(1))

    act_match = re.search(r"Active assignments:\s*([0-9]+)", output)
    if act_match:
        active = int(act_match.group(1))

    return {"balance_cu": balance, "usage_rate": rate, "active_sessions": active}


def build_new_command(
    colab_bin: str,
    target: str,
    session_name: str,
    high_mem: bool = False,
) -> list[str]:
    """Build `colab new` CLI command, omitting `--high-mem` on single-shape targets."""
    norm = target.strip().upper()
    if norm not in SUPPORTED_TARGETS:
        raise ValueError(f"Unsupported target: {target}")

    cmd = [colab_bin, "new", "-s", session_name]
    if norm in TPU_TARGETS:
        cmd.extend(["--tpu", norm.lower()])
    else:
        cmd.extend(["--gpu", norm])

    if high_mem and norm in MULTI_SHAPE_TARGETS:
        cmd.append("--high-mem")
    return cmd


def classify_result(returncode: int, output: str, timed_out: bool) -> str:
    """Classify a `colab new` attempt into a normalized status label."""
    text = output or ""
    lower = text.lower()

    auth_markers = (
        "enter the authorization code",
        "eof when reading a line",
        "unauthorized",
        "http 401",
        "http 403",
        "401 unauthorized",
        "403 forbidden",
        "invalid_grant",
        "oauth",
    )
    if any(marker in lower for marker in auth_markers) and (
        returncode != 0 or "enter the authorization code" in lower
    ):
        return "AUTH_ERROR"

    if timed_out or "timed out" in lower or "readtimeout" in lower:
        return "TIMEOUT"

    if returncode == 0 and ("session ready" in lower or "creating session" in lower):
        return "AVAILABLE"

    if "http 503" in lower or "503" in lower or "service unavailable" in lower:
        return "UNAVAILABLE_503"

    if "412" in lower or "precondition failed" in lower or "too many active sessions" in lower:
        return "LIMIT_412"

    if "http 400" in lower or "backend rejected" in lower:
        return "REJECTED_400"

    return "ERROR"


def _escape_applescript(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def notify_macos(title: str, message: str) -> None:
    """Send a best-effort macOS desktop notification and terminal bell."""
    try:
        sys.stdout.write("\a")
        sys.stdout.flush()
    except OSError:
        pass

    if sys.platform != "darwin":
        return

    osascript = shutil.which("osascript")
    if not osascript:
        return

    script = (
        f'display notification "{_escape_applescript(message)}" '
        f'with title "{_escape_applescript(title)}"'
    )
    try:
        subprocess.run(
            [osascript, "-e", script],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        pass


def _run_cli(
    cmd: list[str],
    timeout_sec: float,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, str, bool]:
    """Run a `colab` subprocess safely with DEVNULL stdin and hard timeout."""
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)

    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            env=env,
            check=False,
        )
        combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
        return proc.returncode, combined, False
    except subprocess.TimeoutExpired as exc:
        out_parts = []
        for stream in (exc.stdout, exc.stderr):
            if isinstance(stream, bytes):
                out_parts.append(stream.decode("utf-8", errors="replace"))
            elif isinstance(stream, str):
                out_parts.append(stream)
        combined = "\n".join(part for part in out_parts if part).strip()
        return 1, combined or f"Subprocess timed out after {timeout_sec}s", True


def get_usage(colab_bin: str) -> tuple[dict[str, float | int | None], str]:
    """Query `colab usage` and check for auth failures."""
    rc, out, timed_out = _run_cli([colab_bin, "usage"], timeout_sec=30)
    if rc != 0 or timed_out:
        status = classify_result(rc, out, timed_out)
        if status == "AUTH_ERROR":
            raise PermissionError(out or "Authentication required.")
        return {"balance_cu": None, "usage_rate": None, "active_sessions": None}, out
    return parse_usage(out), out


def list_sessions(colab_bin: str) -> dict[str, dict[str, str]]:
    """Query `colab sessions` and parse active runtimes."""
    rc, out, timed_out = _run_cli([colab_bin, "sessions"], timeout_sec=30)
    if rc != 0 or timed_out:
        status = classify_result(rc, out, timed_out)
        if status == "AUTH_ERROR":
            raise PermissionError(out or "Authentication required.")
        return {}
    return parse_sessions(out)


def stop_session(colab_bin: str, identifier: str) -> tuple[bool, str]:
    """Stop a session by name or endpoint."""
    rc, out, timed_out = _run_cli([colab_bin, "stop", "-s", identifier], timeout_sec=45)
    return (rc == 0 and not timed_out), out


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


def _summarize_detail(text: str, limit: int = 220) -> str:
    compact = " | ".join(line.strip() for line in (text or "").splitlines() if line.strip())
    if len(compact) > limit:
        return compact[: limit - 3] + "..."
    return compact


def _print_acquired_banner(
    colab_bin: str,
    target: str,
    session_or_endpoint: str,
    is_named_session: bool,
    open_browser: bool,
    no_notify: bool,
) -> None:
    """Print runtime details, browser URL, and follow-up commands on grab success."""
    print("\n" + "=" * 72)
    print(f"[SUCCESS] Acquired Colab {target} runtime: {session_or_endpoint}")
    print("=" * 72)

    _, status_out, _ = _run_cli([colab_bin, "status", "-s", session_or_endpoint], timeout_sec=30)
    if status_out:
        print(status_out)

    url_out = ""
    if is_named_session:
        url_cmd = [colab_bin, "url", "-s", session_or_endpoint]
        if open_browser:
            url_cmd.append("--open")
        rc_url, url_out, _ = _run_cli(url_cmd, timeout_sec=30)
        if rc_url == 0 and url_out:
            print(f"Browser URL: {url_out}")

    print("\nNext commands:")
    print(f"  colab status -s {session_or_endpoint}")
    print(f"  colab exec -s {session_or_endpoint} -f your_script.py")
    if is_named_session and not open_browser:
        print(f"  colab url -s {session_or_endpoint} --open")
    print(f"  colab stop -s {session_or_endpoint}   # Release VM when finished!")
    print("=" * 72 + "\n", flush=True)

    if not no_notify:
        notify_macos(
            f"Colab {target} Available!",
            f"Runtime {session_or_endpoint} is ready and kept alive.",
        )


def _print_summary(
    stats: dict[str, dict[str, int]],
    targets: list[str],
    log_path: Path,
    dry_run: bool,
) -> None:
    """Print per-target summary statistics."""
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


def run_monitor(args: argparse.Namespace) -> int:
    """Execute the monitoring/grabbing loop."""
    targets = parse_targets(args.targets)
    colab_bin = resolve_colab_bin()
    log_path = Path(args.log_file)
    max_rounds = 1 if args.once else args.max_rounds

    interval = args.interval
    if interval < 30:
        print(
            f"[warn] --interval {interval}s is below the 30s safety floor; clamping to 30s.",
            file=sys.stderr,
        )
        interval = 30
    elif interval < 60:
        print(
            f"[warn] --interval {interval}s is aggressive; >= 60s is recommended.",
            file=sys.stderr,
        )

    if args.high_mem:
        omitted = [t for t in targets if t in SINGLE_SHAPE_TARGETS]
        if omitted:
            print(
                f"[info] --high-mem applies only to {', '.join(sorted(MULTI_SHAPE_TARGETS))}; "
                f"automatically omitted for single-shape targets: {', '.join(omitted)}."
            )

    print(
        f"[start] mode={args.mode} targets={','.join(targets)} interval={interval}s "
        f"jitter=0..{args.jitter}s timeout={args.timeout}s min_cu={args.min_cu} "
        f"dry_run={args.dry_run}",
        flush=True,
    )

    stats: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    round_num = 0

    try:
        while True:
            round_num += 1
            now = dt.datetime.now()
            print(
                f"\n[round {round_num}] {now.strftime('%Y-%m-%d %H:%M:%S')} checking account usage...",
                flush=True,
            )

            try:
                usage_info, usage_raw = get_usage(colab_bin)
            except PermissionError as exc:
                print(
                    "[auth-error] Colab CLI authentication failed or expired. "
                    "Please re-authenticate interactively in your terminal (`colab usage` or `colab new`).\n"
                    f"Detail: {_summarize_detail(str(exc))}",
                    file=sys.stderr,
                )
                return 2

            balance_cu = usage_info["balance_cu"]
            active_sessions = usage_info["active_sessions"]
            if balance_cu is not None:
                print(
                    f"[usage] balance={balance_cu:.2f} CU | rate={usage_info['usage_rate']} CU/hr | "
                    f"active={active_sessions}",
                    flush=True,
                )
                if balance_cu < args.min_cu:
                    print(
                        f"[stop] Balance {balance_cu:.2f} CU is below --min-cu {args.min_cu:.2f}. Exiting cleanly.",
                        flush=True,
                    )
                    return 0
            else:
                print(
                    f"[warn] Could not parse `colab usage`: {_summarize_detail(usage_raw)}",
                    file=sys.stderr,
                )

            try:
                baseline_sessions = list_sessions(colab_bin)
            except PermissionError as exc:
                print(
                    "[auth-error] Colab CLI authentication failed during `colab sessions`. "
                    "Please re-authenticate in your terminal.\n"
                    f"Detail: {_summarize_detail(str(exc))}",
                    file=sys.stderr,
                )
                return 2

            if args.dry_run:
                print(f"[dry-run] Active sessions currently on server: {len(baseline_sessions)}")
                for ep, info in baseline_sessions.items():
                    print(
                        f"  - [{info['name']}] {ep} | Hardware: {info['hardware']} | "
                        f"Shape: {info['shape']} | Variant: {info['variant']}"
                    )
                for target in targets:
                    ts_tag = dt.datetime.now().strftime("%H%M%S")
                    sess_name = f"{args.session_prefix}-{target.lower()}-{ts_tag}"
                    cmd = build_new_command(colab_bin, target, sess_name, high_mem=args.high_mem)
                    print(f"[dry-run] Would run ({target}): {' '.join(cmd)}")
                if max_rounds and round_num >= max_rounds:
                    break
            else:
                for idx, target in enumerate(targets):
                    before_sessions = (
                        baseline_sessions if idx == 0 else list_sessions(colab_bin)
                    )
                    now_probe = dt.datetime.now()
                    sess_name = f"{args.session_prefix}-{target.lower()}-{now_probe.strftime('%H%M%S')}"
                    cmd = build_new_command(colab_bin, target, sess_name, high_mem=args.high_mem)

                    print(f"[probe] {target} -> {' '.join(cmd)}", flush=True)
                    t0 = time.monotonic()
                    rc, out, timed_out = _run_cli(
                        cmd,
                        timeout_sec=float(args.timeout) + 30.0,
                        extra_env={
                            "COLAB_CLI_ASSIGN_RETRIES": "0",
                            "COLAB_CLI_REQUEST_TIMEOUT": str(args.timeout),
                        },
                    )
                    duration = round(time.monotonic() - t0, 2)
                    status = classify_result(rc, out, timed_out)
                    session_or_endpoint = ""
                    detail = _summarize_detail(out)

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
                                "balance_cu": balance_cu if balance_cu is not None else "",
                                "active_sessions": active_sessions if active_sessions is not None else "",
                                "detail": detail,
                            },
                        )
                        print(
                            "[auth-error] Colab CLI requested interactive auth or returned 401/403. "
                            "Please re-authenticate in your terminal (`colab usage` or `colab new`).",
                            file=sys.stderr,
                        )
                        return 2

                    if status == "AVAILABLE":
                        session_or_endpoint = sess_name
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
                                "session_or_endpoint": session_or_endpoint,
                                "balance_cu": balance_cu if balance_cu is not None else "",
                                "active_sessions": active_sessions if active_sessions is not None else "",
                                "detail": detail or "Session READY",
                            },
                        )
                        if args.mode == "grab":
                            _print_acquired_banner(
                                colab_bin,
                                target,
                                sess_name,
                                is_named_session=True,
                                open_browser=args.open_browser,
                                no_notify=args.no_notify,
                            )
                            return 0
                        stopped, stop_out = stop_session(colab_bin, sess_name)
                        print(
                            f"[probe] {target} AVAILABLE ({duration}s); released={stopped} "
                            f"{_summarize_detail(stop_out)}",
                            flush=True,
                        )
                    else:
                        # Guard against server-side assignment succeeding after client timeout/503.
                        orphan_endpoint = None
                        orphan_name = ""
                        if status in ("TIMEOUT", "UNAVAILABLE_503"):
                            after_sessions = list_sessions(colab_bin)
                            new_endpoints = set(after_sessions) - set(before_sessions)
                            for ep in sorted(new_endpoints):
                                info = after_sessions[ep]
                                if info.get("hardware", "").upper() == target:
                                    orphan_endpoint = ep
                                    orphan_name = info.get("name", "")
                                    break

                        if orphan_endpoint:
                            status = "AVAILABLE_AFTER_TIMEOUT"
                            identifier = (
                                orphan_name
                                if orphan_name and orphan_name != "?"
                                else orphan_endpoint
                            )
                            session_or_endpoint = identifier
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
                                    "session_or_endpoint": identifier,
                                    "balance_cu": balance_cu if balance_cu is not None else "",
                                    "active_sessions": active_sessions if active_sessions is not None else "",
                                    "detail": f"Detected newly created runtime {orphan_endpoint} after {detail}",
                                },
                            )
                            if args.mode == "grab":
                                _print_acquired_banner(
                                    colab_bin,
                                    target,
                                    identifier,
                                    is_named_session=(identifier == orphan_name),
                                    open_browser=args.open_browser,
                                    no_notify=args.no_notify,
                                )
                                return 0
                            stopped, stop_out = stop_session(colab_bin, identifier)
                            print(
                                f"[probe] {target} {status} ({orphan_endpoint}); released={stopped} "
                                f"{_summarize_detail(stop_out)}",
                                flush=True,
                            )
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
                                    "balance_cu": balance_cu if balance_cu is not None else "",
                                    "active_sessions": active_sessions if active_sessions is not None else "",
                                    "detail": detail,
                                },
                            )
                            print(
                                f"[result] {target}: {status} ({duration}s) - {detail}",
                                flush=True,
                            )

                    if idx < len(targets) - 1 and args.gap > 0:
                        time.sleep(args.gap)

                if max_rounds and round_num >= max_rounds:
                    break

            jitter_sec = random.uniform(0, max(0.0, float(args.jitter)))
            sleep_sec = interval + jitter_sec
            print(f"[sleep] Waiting {sleep_sec:.1f}s before next round...", flush=True)
            time.sleep(sleep_sec)

    except KeyboardInterrupt:
        print("\n[exit] Interrupted by user.", flush=True)
    finally:
        _print_summary(stats, targets, log_path, dry_run=args.dry_run)

    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser."""
    default_log = str(Path(__file__).with_name("colab_availability.csv"))
    parser = argparse.ArgumentParser(
        description=(
            "Monitor Google Colab GPU/TPU availability via `colab` CLI, log probes to CSV, "
            "and optionally keep the first acquired runtime."
        )
    )
    parser.add_argument(
        "--targets",
        default="H100,A100,G4",
        help="Comma-separated accelerators in priority order (default: H100,A100,G4). "
        "Supported: H100, A100, G4, L4, T4, V6E1, V5E1.",
    )
    parser.add_argument(
        "--mode",
        choices=["grab", "probe"],
        default="grab",
        help="'grab' keeps the first allocated runtime and exits; 'probe' logs availability and stops it immediately.",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=300,
        help="Seconds between polling rounds (default: 300; minimum floor: 30).",
    )
    parser.add_argument(
        "--jitter",
        type=int,
        default=15,
        help="Random jitter in seconds (0..N) added to --interval (default: 15).",
    )
    parser.add_argument(
        "--gap",
        type=int,
        default=5,
        help="Seconds to pause between targets in the same round (default: 5).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=45,
        help="Per-attempt COLAB_CLI_REQUEST_TIMEOUT in seconds (default: 45).",
    )
    parser.add_argument(
        "--high-mem",
        action="store_true",
        help="Request --high-mem where supported (A100, T4); automatically omitted for single-shape accelerators.",
    )
    parser.add_argument(
        "--min-cu",
        type=float,
        default=10.0,
        help="Minimum compute-unit balance required to continue polling (default: 10.0).",
    )
    parser.add_argument(
        "--max-rounds",
        type=int,
        default=0,
        help="Maximum polling rounds (0 = unlimited, default: 0).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single round and exit (equivalent to --max-rounds 1).",
    )
    parser.add_argument(
        "--log-file",
        default=default_log,
        help=f"CSV log path (default: {default_log}).",
    )
    parser.add_argument(
        "--session-prefix",
        default="mon",
        help="Prefix for allocated session names (default: mon).",
    )
    parser.add_argument(
        "--open-browser",
        action="store_true",
        help="In grab mode, open the acquired session in browser via `colab url --open`.",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="Disable macOS desktop notifications.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check live `colab usage` and `colab sessions`, print commands, and exit without allocating VMs.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        parse_targets(args.targets)
    except ValueError as exc:
        parser.error(str(exc))

    try:
        return run_monitor(args)
    except FileNotFoundError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
