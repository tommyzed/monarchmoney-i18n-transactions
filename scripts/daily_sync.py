#!/usr/bin/env python3
"""
Daily Monarch Money Sync Orchestrator
Runs all 4 daily Monarch Money update scripts sequentially as subprocesses,
with configurable pauses between steps so Monarch's API and server-side
aggregates have time to settle. Designed to run as a single Railway cronjob.

Execution order:
    1. refresh_monarch_accounts.py  (trigger bank/provider sync & wait)
    2. spending_report.py --save-db
    3. net_worth_report.py --save-db
    4. investments_report.py --save-db

Usage:
    python scripts/daily_sync.py
    python scripts/daily_sync.py --dry-run
    python scripts/daily_sync.py --post-refresh-delay 60 --step-delay 15
    python scripts/daily_sync.py --fail-fast
    python scripts/daily_sync.py --skip refresh_accounts
    python scripts/daily_sync.py --refresh-timeout 300 --refresh-poll-delay 10 --fail-on-refresh-timeout
"""

import argparse
import logging
import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

logger = logging.getLogger("daily_sync")

STEP_ORDER = ("refresh_accounts", "spending", "net_worth", "investments")
SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent


@dataclass(frozen=True)
class StepSpec:
    name: str
    label: str
    cmd: List[str]
    delay_after_type: str  # "post_refresh" or "step"


def parse_skip_steps(values: Optional[List[str]]) -> Set[str]:
    """Parse repeatable and/or comma-separated step names and validate them."""
    if not values:
        return set()
    parsed: Set[str] = set()
    invalid: List[str] = []
    for raw in values:
        for part in str(raw).split(","):
            name = part.strip()
            if not name:
                continue
            if name not in STEP_ORDER:
                invalid.append(name)
            else:
                parsed.add(name)
    if invalid:
        valid_str = ", ".join(STEP_ORDER)
        bad_str = ", ".join(invalid)
        raise ValueError(
            f"Unknown step name(s) in --skip: {bad_str}. Valid choices: {valid_str}"
        )
    return parsed


def build_steps(
    email: Optional[str] = None,
    debug: bool = False,
    refresh_timeout: Optional[int] = None,
    refresh_poll_delay: Optional[int] = None,
    fail_on_refresh_timeout: bool = False,
    python_executable: Optional[str] = None,
) -> List[StepSpec]:
    """Build the ordered list of daily sync subprocess commands."""
    py = python_executable or sys.executable

    refresh_cmd = [py, str(SCRIPTS_DIR / "refresh_monarch_accounts.py")]
    if email:
        refresh_cmd.extend(["--email", email])
    if refresh_timeout is not None:
        refresh_cmd.extend(["--timeout", str(refresh_timeout)])
    if refresh_poll_delay is not None:
        refresh_cmd.extend(["--delay", str(refresh_poll_delay)])
    if fail_on_refresh_timeout:
        refresh_cmd.append("--fail-on-timeout")
    if debug:
        refresh_cmd.append("--debug")

    common_report_flags: List[str] = []
    if email:
        common_report_flags.extend(["--email", email])
    if debug:
        common_report_flags.append("--debug")

    return [
        StepSpec(
            name="refresh_accounts",
            label="Refresh Monarch Money Accounts",
            cmd=refresh_cmd,
            delay_after_type="post_refresh",
        ),
        StepSpec(
            name="spending",
            label="Update Spending",
            cmd=[py, str(SCRIPTS_DIR / "spending_report.py"), "--save-db", *common_report_flags],
            delay_after_type="step",
        ),
        StepSpec(
            name="net_worth",
            label="Update Net Worth",
            cmd=[py, str(SCRIPTS_DIR / "net_worth_report.py"), "--save-db", *common_report_flags],
            delay_after_type="step",
        ),
        StepSpec(
            name="investments",
            label="Update Investments",
            cmd=[py, str(SCRIPTS_DIR / "investments_report.py"), "--save-db", *common_report_flags],
            delay_after_type="step",
        ),
    ]


def _format_cmd(cmd: List[str]) -> str:
    return " ".join(shlex.quote(part) for part in cmd)


def _format_delay(seconds: float) -> str:
    return f"{int(seconds)}s" if float(seconds).is_integer() else f"{seconds:.1f}s"


def run_daily_sync(
    steps: List[StepSpec],
    skip_steps: Optional[Set[str]] = None,
    post_refresh_delay: float = 60.0,
    step_delay: float = 15.0,
    fail_fast: bool = False,
    dry_run: bool = False,
    runner: Optional[Callable[..., Any]] = None,
    sleep_fn: Optional[Callable[[float], Any]] = None,
) -> Dict[str, Any]:
    """Execute the daily sync steps sequentially with delays between active steps."""
    skip_set = skip_steps or set()
    exec_fn = runner or subprocess.run
    pause_fn = sleep_fn or time.sleep

    t_total = time.monotonic()
    step_results: List[Dict[str, Any]] = []
    failed_steps: List[str] = []
    total_steps = len(steps)

    for idx, step in enumerate(steps):
        if step.name in skip_set:
            logger.info(f"[{idx + 1}/{total_steps}] Skipping {step.label} ({step.name})")
            step_results.append(
                {
                    "name": step.name,
                    "label": step.label,
                    "command": _format_cmd(step.cmd),
                    "status": "skipped",
                    "returncode": None,
                    "elapsed_seconds": 0.0,
                }
            )
            continue

        has_next_active = any(s.name not in skip_set for s in steps[idx + 1 :])
        delay_secs = (
            post_refresh_delay if step.name == "refresh_accounts" else step_delay
        )

        if dry_run:
            logger.info(
                f"[{idx + 1}/{total_steps}] [DRY RUN] Would run {step.label}: "
                f"{_format_cmd(step.cmd)}"
            )
            step_results.append(
                {
                    "name": step.name,
                    "label": step.label,
                    "command": _format_cmd(step.cmd),
                    "status": "dry_run",
                    "returncode": 0,
                    "elapsed_seconds": 0.0,
                }
            )
            if has_next_active and delay_secs > 0:
                logger.info(
                    f"[DRY RUN] Would wait {_format_delay(delay_secs)} before next step."
                )
            continue

        logger.info(f"[{idx + 1}/{total_steps}] Running {step.label}...")
        sys.stdout.flush()
        sys.stderr.flush()

        t_step = time.monotonic()
        error_msg: Optional[str] = None
        try:
            proc = exec_fn(step.cmd, cwd=str(REPO_ROOT), check=False)
            returncode = int(proc.returncode)
        except Exception as exc:
            returncode = 1
            error_msg = f"{type(exc).__name__}: {exc}"
            logger.error(f"Failed to launch step '{step.name}': {error_msg}")

        elapsed = round(time.monotonic() - t_step, 2)
        status = "passed" if returncode == 0 else "failed"

        record: Dict[str, Any] = {
            "name": step.name,
            "label": step.label,
            "command": _format_cmd(step.cmd),
            "status": status,
            "returncode": returncode,
            "elapsed_seconds": elapsed,
        }
        if error_msg:
            record["error"] = error_msg
        step_results.append(record)

        if returncode != 0:
            failed_steps.append(step.name)
            logger.error(
                f"Step '{step.name}' failed with exit code {returncode} "
                f"after {elapsed:.2f}s"
            )
            if fail_fast:
                logger.error("Fail-fast enabled; aborting remaining steps.")
                for rem in steps[idx + 1 :]:
                    if rem.name in skip_set:
                        step_results.append(
                            {
                                "name": rem.name,
                                "label": rem.label,
                                "command": _format_cmd(rem.cmd),
                                "status": "skipped",
                                "returncode": None,
                                "elapsed_seconds": 0.0,
                            }
                        )
                    else:
                        step_results.append(
                            {
                                "name": rem.name,
                                "label": rem.label,
                                "command": _format_cmd(rem.cmd),
                                "status": "aborted",
                                "returncode": None,
                                "elapsed_seconds": 0.0,
                            }
                        )
                break
        else:
            logger.info(
                f"[{idx + 1}/{total_steps}] Completed {step.label} in {elapsed:.2f}s"
            )

        if has_next_active and delay_secs > 0:
            logger.info(f"Waiting {_format_delay(delay_secs)} before next step...")
            sys.stdout.flush()
            pause_fn(delay_secs)

    total_elapsed = round(time.monotonic() - t_total, 2)
    return {
        "steps": step_results,
        "failed_steps": failed_steps,
        "succeeded": len(failed_steps) == 0,
        "elapsed_seconds": total_elapsed,
        "dry_run": dry_run,
    }


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run all 4 daily Monarch Money sync/update scripts sequentially."
    )
    parser.add_argument(
        "--post-refresh-delay",
        type=float,
        default=60.0,
        help="Seconds to wait after account refresh before running reports (default: 60).",
    )
    parser.add_argument(
        "--step-delay",
        type=float,
        default=15.0,
        help="Seconds to wait between report update steps (default: 15).",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        default=False,
        help="Stop immediately if any step fails instead of running remaining steps.",
    )
    parser.add_argument(
        "--skip",
        action="append",
        default=None,
        help=(
            "Step(s) to skip (repeatable or comma-separated): "
            + ", ".join(STEP_ORDER)
            + "."
        ),
    )
    parser.add_argument(
        "--email",
        type=str,
        default=None,
        help="Optional Monarch account email forwarded to each step.",
    )
    parser.add_argument(
        "--refresh-timeout",
        type=int,
        default=None,
        help="Optional --timeout override for refresh_monarch_accounts.py.",
    )
    parser.add_argument(
        "--refresh-poll-delay",
        type=int,
        default=None,
        help="Optional --delay override for refresh_monarch_accounts.py.",
    )
    parser.add_argument(
        "--fail-on-refresh-timeout",
        action="store_true",
        default=False,
        help="Forward --fail-on-timeout to refresh_monarch_accounts.py.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Print planned commands and delays without executing.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        default=False,
        help="Enable debug logging and forward --debug to each step.",
    )
    args = parser.parse_args(argv)

    if args.post_refresh_delay < 0:
        parser.error("--post-refresh-delay must be non-negative.")
    if args.step_delay < 0:
        parser.error("--step-delay must be non-negative.")

    return args


def print_summary(result: Dict[str, Any]) -> None:
    header = "DAILY MONARCH SYNC SUMMARY"
    print("=" * len(header))
    print(header)
    print("=" * len(header))
    for item in result["steps"]:
        rc = "-" if item["returncode"] is None else str(item["returncode"])
        print(
            f"  {item['label']:<32} | {item['status']:<8} | "
            f"rc={rc:<3} | {item['elapsed_seconds']:>6.2f}s"
        )
        if item.get("error"):
            print(f"    error: {item['error']}")
    print("-" * len(header))
    overall = "DRY RUN" if result["dry_run"] else ("SUCCESS" if result["succeeded"] else "FAILED")
    print(f"Overall Status      : {overall}")
    if result["failed_steps"]:
        print(f"Failed Steps        : {', '.join(result['failed_steps'])}")
    print(f"Total Elapsed       : {result['elapsed_seconds']:.2f}s")
    print("=" * len(header))


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    try:
        skip_steps = parse_skip_steps(args.skip)
    except ValueError as err:
        print(f"❌ {err}", file=sys.stderr)
        return 2

    if args.debug:
        log_level = logging.DEBUG
    else:
        env_level = os.getenv("LOG_LEVEL", "INFO").strip().upper()
        log_level = getattr(logging, env_level, logging.INFO)

    logging.basicConfig(
        level=log_level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
        force=True,
    )

    steps = build_steps(
        email=args.email,
        debug=args.debug,
        refresh_timeout=args.refresh_timeout,
        refresh_poll_delay=args.refresh_poll_delay,
        fail_on_refresh_timeout=args.fail_on_refresh_timeout,
    )

    result = run_daily_sync(
        steps=steps,
        skip_steps=skip_steps,
        post_refresh_delay=args.post_refresh_delay,
        step_delay=args.step_delay,
        fail_fast=args.fail_fast,
        dry_run=args.dry_run,
    )
    print_summary(result)
    return 0 if result["succeeded"] else 1


if __name__ == "__main__":
    sys.exit(main())
