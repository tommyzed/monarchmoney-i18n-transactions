#!/usr/bin/env python3
"""
Monarch Money Account Refresh Script
Triggers Monarch Money to refresh balances and transactions from connected
banks and data providers (Plaid, Finicity, MX, etc.). Designed to be run as
a daily cronjob (e.g., on Railway).

Usage:
    python scripts/refresh_monarch_accounts.py
    python scripts/refresh_monarch_accounts.py --dry-run
    python scripts/refresh_monarch_accounts.py --no-wait
    python scripts/refresh_monarch_accounts.py --timeout 300 --delay 10 --fail-on-timeout
    python scripts/refresh_monarch_accounts.py --account-id 123,456
    python scripts/refresh_monarch_accounts.py --exclude-account-id 789
    python scripts/refresh_monarch_accounts.py --json
"""

import argparse
import asyncio
import logging
import json
import os
import sys
import time
import traceback
from collections import Counter
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger("refresh_monarch_accounts")

# Ensure repository root is on sys.path
repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from bridge_app.database import AsyncSessionLocal, engine
from bridge_app.services.monarch import get_latest_credentials, get_monarch_client


def parse_account_id_list(values: Optional[List[str]]) -> Optional[Set[str]]:
    """Parse repeatable and/or comma-separated account ID CLI arguments into a set."""
    if not values:
        return None
    parsed: Set[str] = set()
    for raw in values:
        for part in str(raw).split(","):
            item = part.strip()
            if item:
                parsed.add(item)
    return parsed if parsed else None


def select_refreshable_accounts(
    accounts: List[Dict[str, Any]],
    include_ids: Optional[Set[str]] = None,
    exclude_ids: Optional[Set[str]] = None,
) -> Tuple[List[Dict[str, Any]], List[Tuple[Dict[str, Any], str]]]:
    """Partition Monarch accounts into (refreshable, skipped) with skip reasons.

    Hidden/list-hidden accounts are intentionally retained because they can
    still be active synced accounts.
    """
    refreshable: List[Dict[str, Any]] = []
    skipped: List[Tuple[Dict[str, Any], str]] = []

    for account in accounts:
        if not isinstance(account, dict):
            continue

        account_id = account.get("id")
        if account_id is None or str(account_id).strip() == "":
            skipped.append((account, "missing_id"))
            continue

        account_id_str = str(account_id)

        if include_ids is not None and account_id_str not in include_ids:
            skipped.append((account, "not_selected"))
            continue

        if exclude_ids is not None and account_id_str in exclude_ids:
            skipped.append((account, "excluded"))
            continue

        if account.get("isManual"):
            skipped.append((account, "manual"))
            continue

        if account.get("syncDisabled"):
            skipped.append((account, "sync_disabled"))
            continue

        if account.get("deactivatedAt"):
            skipped.append((account, "deactivated"))
            continue

        cred = account.get("credential")
        if isinstance(cred, dict):
            if cred.get("disconnectedFromDataProviderAt"):
                skipped.append((account, "disconnected"))
                continue
            if cred.get("updateRequired"):
                skipped.append((account, "update_required"))
                continue
        elif not account.get("dataProvider"):
            skipped.append((account, "no_credential"))
            continue

        refreshable.append(account)

    return refreshable, skipped


def summarize_account(account: Dict[str, Any]) -> Dict[str, Any]:
    """Extract concise metadata for logging and JSON output."""
    institution = account.get("institution")
    cred = account.get("credential")
    data_provider = account.get("dataProvider")
    if not data_provider and isinstance(cred, dict):
        data_provider = cred.get("dataProvider")
    return {
        "id": str(account.get("id")) if account.get("id") is not None else None,
        "display_name": account.get("displayName") or "",
        "institution": institution.get("name") if isinstance(institution, dict) else None,
        "data_provider": data_provider,
        "last_updated_at": account.get("displayLastUpdatedAt") or account.get("updatedAt"),
    }


def _extract_accounts(response: Any) -> List[Dict[str, Any]]:
    if isinstance(response, dict):
        accounts = response.get("accounts")
        if isinstance(accounts, list):
            return accounts
    return []


async def refresh_monarch_accounts(
    email: Optional[str] = None,
    account_ids: Optional[Set[str]] = None,
    exclude_account_ids: Optional[Set[str]] = None,
    wait: bool = True,
    timeout: int = 300,
    delay: int = 10,
    dry_run: bool = False,
    mm=None,
) -> Dict[str, Any]:
    """Trigger a Monarch Money refresh for active, syncable accounts."""
    t_start = time.monotonic()
    if email:
        os.environ["MM_EMAIL"] = email

    if mm is None:
        async with AsyncSessionLocal() as session:
            logger.debug("Looking up latest Monarch Money credentials in database...")
            creds = await get_latest_credentials(session)
            if not creds:
                raise RuntimeError(
                    "No Monarch Money credentials found in database. Run 'python scripts/cookie_login.py' first."
                )
            logger.debug(f"Found credentials record id={creds.id}")

            t_auth = time.monotonic()
            mm = await get_monarch_client(session, creds.id)
            logger.info(
                f"Monarch client ready in {time.monotonic() - t_auth:.2f}s "
                f"(timeout={getattr(mm, 'timeout', '?')}s)"
            )

    logger.info("Fetching Monarch Money accounts...")
    accounts_res = await mm.get_accounts()
    all_accounts = _extract_accounts(accounts_res)

    refreshable, skipped = select_refreshable_accounts(
        all_accounts,
        include_ids=account_ids,
        exclude_ids=exclude_account_ids,
    )

    skipped_by_reason = dict(sorted(Counter(reason for _, reason in skipped).items()))
    refreshed_summaries = [summarize_account(acc) for acc in refreshable]
    skipped_summaries = [
        {**summarize_account(acc), "reason": reason} for acc, reason in skipped
    ]

    logger.info(
        f"Discovered {len(all_accounts)} accounts: "
        f"{len(refreshable)} refreshable, {len(skipped)} skipped "
        f"({skipped_by_reason or 'none'})"
    )

    for acc, reason in skipped:
        if reason in ("update_required", "disconnected"):
            info = summarize_account(acc)
            inst_label = info["institution"] or "Unknown institution"
            logger.warning(
                f"Skipping account '{info['display_name']}' ({info['id']}) "
                f"at {inst_label}: {reason}"
            )

    result: Dict[str, Any] = {
        "status": "dry_run",
        "total_accounts": len(all_accounts),
        "refreshable_count": len(refreshable),
        "skipped_count": len(skipped),
        "skipped_by_reason": skipped_by_reason,
        "refreshed_accounts": refreshed_summaries,
        "skipped_accounts": skipped_summaries,
        "completed": None,
        "timed_out": False,
        "elapsed_seconds": 0.0,
        "polls": 0,
    }

    if dry_run:
        result["elapsed_seconds"] = round(time.monotonic() - t_start, 2)
        logger.info("Dry run enabled; skipping forceRefreshAccounts mutation.")
        return result

    if not refreshable:
        result["status"] = "no_accounts"
        result["elapsed_seconds"] = round(time.monotonic() - t_start, 2)
        logger.warning("No refreshable accounts found; nothing to refresh.")
        return result

    target_ids = [str(acc["id"]) for acc in refreshable]
    logger.info(f"Requesting refresh for {len(target_ids)} account(s)...")
    await mm.request_accounts_refresh(target_ids)
    logger.info("Refresh request accepted by Monarch Money.")

    if not wait:
        result["status"] = "triggered"
        result["elapsed_seconds"] = round(time.monotonic() - t_start, 2)
        return result

    deadline = time.monotonic() + max(0, timeout)
    completed = False
    polls = 0

    while True:
        remaining = deadline - time.monotonic()
        if delay > 0 and remaining > 0:
            sleep_secs = min(delay, remaining)
            logger.debug(f"Waiting {sleep_secs:.1f}s before polling sync status...")
            await asyncio.sleep(sleep_secs)

        polls += 1
        completed = bool(await mm.is_accounts_refresh_complete(target_ids))
        logger.info(
            f"Poll #{polls}: refresh complete={completed} "
            f"(elapsed={time.monotonic() - t_start:.1f}s)"
        )
        if completed or time.monotonic() >= deadline:
            break

    updated_timestamp_count = 0
    try:
        post_res = await mm.get_accounts()
        post_by_id = {
            str(acc["id"]): summarize_account(acc)
            for acc in _extract_accounts(post_res)
            if isinstance(acc, dict) and acc.get("id") is not None
        }
        for summary in refreshed_summaries:
            post_summary = post_by_id.get(summary["id"])
            new_ts = post_summary["last_updated_at"] if post_summary else None
            changed = bool(new_ts and new_ts != summary["last_updated_at"])
            summary["new_last_updated_at"] = new_ts
            summary["timestamp_updated"] = changed
            if changed:
                updated_timestamp_count += 1
    except Exception as err:
        logger.warning(f"Could not fetch post-refresh account timestamps: {err}")

    result["completed"] = completed
    result["timed_out"] = not completed
    result["status"] = "completed" if completed else "timed_out"
    result["polls"] = polls
    result["updated_timestamp_count"] = updated_timestamp_count
    result["elapsed_seconds"] = round(time.monotonic() - t_start, 2)

    if result["timed_out"]:
        logger.warning(
            f"Timed out after {timeout}s waiting for all accounts to finish syncing. "
            "Remaining institution syncs will continue asynchronously on Monarch's side."
        )
    else:
        logger.info(
            f"All {len(target_ids)} account(s) finished syncing in "
            f"{result['elapsed_seconds']:.2f}s ({updated_timestamp_count} timestamp(s) updated)."
        )

    return result


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Trigger a Monarch Money bank/data-provider account refresh."
    )
    parser.add_argument(
        "--email",
        type=str,
        default=None,
        help="Optional Monarch account email to query credentials for.",
    )
    parser.add_argument(
        "--account-id",
        action="append",
        default=None,
        help="Limit refresh to specific account ID(s); repeatable or comma-separated.",
    )
    parser.add_argument(
        "--exclude-account-id",
        action="append",
        default=None,
        help="Exclude specific account ID(s); repeatable or comma-separated.",
    )
    parser.add_argument(
        "--no-wait",
        action="store_true",
        default=False,
        help="Trigger refresh and exit without polling for completion.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="Max seconds to wait for sync completion (default: 300).",
    )
    parser.add_argument(
        "--delay",
        type=int,
        default=10,
        help="Seconds between completion status polls (default: 10).",
    )
    parser.add_argument(
        "--fail-on-timeout",
        action="store_true",
        default=False,
        help="Exit with code 2 if sync does not finish before --timeout.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="List accounts that would be refreshed without triggering a refresh.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Output structured JSON to stdout (logs go to stderr).",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        default=False,
        help="Enable verbose debug logging.",
    )
    return parser.parse_args(argv)


def print_formatted_summary(result: Dict[str, Any]) -> None:
    header = "MONARCH MONEY ACCOUNT REFRESH"
    print("=" * len(header))
    print(header)
    print("=" * len(header))
    print(f"Status              : {result['status']}")
    print(f"Total Accounts      : {result['total_accounts']}")
    print(f"Refreshable         : {result['refreshable_count']}")
    print(f"Skipped             : {result['skipped_count']}")
    if result.get("skipped_by_reason"):
        reasons = ", ".join(
            f"{k}={v}" for k, v in result["skipped_by_reason"].items()
        )
        print(f"Skip Breakdown      : {reasons}")
    if result.get("polls"):
        print(f"Polls               : {result['polls']}")
    if "updated_timestamp_count" in result:
        print(f"Timestamps Updated  : {result['updated_timestamp_count']}")
    print(f"Elapsed Seconds     : {result['elapsed_seconds']:.2f}s")

    refreshed = result.get("refreshed_accounts") or []
    if refreshed:
        print()
        print("Targeted Accounts:")
        for acc in refreshed:
            inst = acc.get("institution") or "Unknown institution"
            provider = acc.get("data_provider") or "unknown"
            suffix = ""
            if "timestamp_updated" in acc:
                suffix = " [updated]" if acc["timestamp_updated"] else " [unchanged]"
            print(
                f"  - {acc.get('display_name')} ({acc.get('id')}) | "
                f"{inst} ({provider}){suffix}"
            )

    skipped = result.get("skipped_accounts") or []
    if skipped:
        print()
        print("Skipped Accounts:")
        for acc in skipped:
            inst = acc.get("institution") or "No institution"
            print(
                f"  - {acc.get('display_name')} ({acc.get('id')}) | "
                f"{inst} [{acc.get('reason')}]"
            )
    print("=" * len(header))


async def _run_and_cleanup(
    email: Optional[str],
    account_ids: Optional[Set[str]],
    exclude_account_ids: Optional[Set[str]],
    wait: bool,
    timeout: int,
    delay: int,
    dry_run: bool,
) -> Dict[str, Any]:
    try:
        return await refresh_monarch_accounts(
            email=email,
            account_ids=account_ids,
            exclude_account_ids=exclude_account_ids,
            wait=wait,
            timeout=timeout,
            delay=delay,
            dry_run=dry_run,
        )
    finally:
        await engine.dispose()


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    if args.debug:
        log_level = logging.DEBUG
    else:
        env_level = os.getenv("LOG_LEVEL", "INFO").strip().upper()
        log_level = getattr(logging, env_level, logging.INFO)

    logging.basicConfig(
        level=log_level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr if args.json else sys.stdout,
        force=True,
    )
    logging.getLogger("gql").setLevel(logging.WARNING)

    include_ids = parse_account_id_list(args.account_id)
    exclude_ids = parse_account_id_list(args.exclude_account_id)

    try:
        result = asyncio.run(
            _run_and_cleanup(
                email=args.email,
                account_ids=include_ids,
                exclude_account_ids=exclude_ids,
                wait=not args.no_wait,
                timeout=args.timeout,
                delay=args.delay,
                dry_run=args.dry_run,
            )
        )

        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print_formatted_summary(result)

        if result.get("timed_out") and args.fail_on_timeout:
            return 2
        return 0
    except Exception as e:
        err_detail = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        print(f"❌ Error refreshing Monarch accounts: {err_detail}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
