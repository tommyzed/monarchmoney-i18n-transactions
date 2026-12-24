import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from scripts import refresh_monarch_accounts as refresh_mod


FIXTURE_PATH = Path(__file__).parent / "get_accounts.json"


def _make_account(
    account_id="acc-1",
    display_name="Checking",
    is_manual=False,
    sync_disabled=False,
    deactivated_at=None,
    hide_from_list=False,
    is_hidden=False,
    data_provider="plaid",
    credential=...,
    institution_name="Test Bank",
    last_updated_at="2026-12-23T08:00:00+00:00",
):
    if credential is ...:
        credential = {
            "id": f"cred-{account_id}",
            "updateRequired": False,
            "disconnectedFromDataProviderAt": None,
            "dataProvider": data_provider.upper() if data_provider else None,
        }
    return {
        "id": account_id,
        "displayName": display_name,
        "isManual": is_manual,
        "syncDisabled": sync_disabled,
        "deactivatedAt": deactivated_at,
        "hideFromList": hide_from_list,
        "isHidden": is_hidden,
        "dataProvider": data_provider,
        "credential": credential,
        "institution": {"name": institution_name} if institution_name else None,
        "displayLastUpdatedAt": last_updated_at,
    }


def _make_mock_mm(
    pre_accounts,
    post_accounts=None,
    complete_sequence=None,
):
    mm = AsyncMock()
    if post_accounts is not None:
        mm.get_accounts = AsyncMock(
            side_effect=[
                {"accounts": pre_accounts},
                {"accounts": post_accounts},
            ]
        )
    else:
        mm.get_accounts = AsyncMock(return_value={"accounts": pre_accounts})
    mm.request_accounts_refresh = AsyncMock(return_value=True)
    if complete_sequence is not None:
        mm.is_accounts_refresh_complete = AsyncMock(side_effect=complete_sequence)
    else:
        mm.is_accounts_refresh_complete = AsyncMock(return_value=True)
    return mm


def test_select_refreshable_accounts_filters_non_syncable():
    accounts = [
        _make_account("missing", display_name="No ID"),
        _make_account("ok-1", display_name="Active Checking"),
        _make_account("ok-hidden", display_name="Hidden Brokerage", hide_from_list=True, is_hidden=True),
        _make_account("manual-1", display_name="Cash Wallet", is_manual=True, credential=None, data_provider=None),
        _make_account("disabled-1", display_name="Frozen Card", sync_disabled=True),
        _make_account("closed-1", display_name="Closed Loan", deactivated_at="2026-01-01"),
        _make_account(
            "disc-1",
            display_name="Disconnected Bank",
            credential={
                "updateRequired": False,
                "disconnectedFromDataProviderAt": "2026-10-01T00:00:00+00:00",
                "dataProvider": "PLAID",
            },
        ),
        _make_account(
            "upd-1",
            display_name="Needs MFA",
            credential={
                "updateRequired": True,
                "disconnectedFromDataProviderAt": None,
                "dataProvider": "PLAID",
            },
        ),
        _make_account("nocred-1", display_name="Orphan", credential=None, data_provider=None),
    ]
    accounts[0]["id"] = ""

    refreshable, skipped = refresh_mod.select_refreshable_accounts(accounts)
    assert [a["id"] for a in refreshable] == ["ok-1", "ok-hidden"]
    reasons = {a["id"] or a["displayName"]: reason for a, reason in skipped}
    assert reasons == {
        "No ID": "missing_id",
        "manual-1": "manual",
        "disabled-1": "sync_disabled",
        "closed-1": "deactivated",
        "disc-1": "disconnected",
        "upd-1": "update_required",
        "nocred-1": "no_credential",
    }

    # Also verify against the repository's real get_accounts.json fixture.
    fixture_data = json.loads(FIXTURE_PATH.read_text())
    fx_refreshable, fx_skipped = refresh_mod.select_refreshable_accounts(fixture_data["accounts"])
    assert [a["id"] for a in fx_refreshable] == [
        "900000000",
        "900000002",
        "900000000012",
        "90000000020",
        "90000000022",
    ]
    fx_reasons = {a["id"]: reason for a, reason in fx_skipped}
    assert fx_reasons == {
        "9000000007": "sync_disabled",
        "90000000030": "sync_disabled",
    }


def test_select_refreshable_accounts_include_and_exclude_ids():
    assert refresh_mod.parse_account_id_list(None) is None
    assert refresh_mod.parse_account_id_list(["", "  "]) is None
    parsed = refresh_mod.parse_account_id_list([" a1, a2 ", "a3"])
    assert parsed == {"a1", "a2", "a3"}

    accounts = [
        _make_account("a1", display_name="One"),
        _make_account("a2", display_name="Two"),
        _make_account("a3", display_name="Three"),
    ]
    refreshable, skipped = refresh_mod.select_refreshable_accounts(
        accounts,
        include_ids={"a1", "a2"},
        exclude_ids={"a2"},
    )
    assert [a["id"] for a in refreshable] == ["a1"]
    assert {a["id"]: reason for a, reason in skipped} == {
        "a2": "excluded",
        "a3": "not_selected",
    }


async def test_refresh_and_wait_success():
    pre = [
        _make_account("ok-1", display_name="Checking", last_updated_at="2026-12-23T08:00:00+00:00"),
        _make_account("manual-1", display_name="Manual Cash", is_manual=True, credential=None, data_provider=None),
        _make_account(
            "upd-1",
            display_name="Broken Bank",
            credential={"updateRequired": True, "disconnectedFromDataProviderAt": None},
        ),
    ]
    post = [
        _make_account("ok-1", display_name="Checking", last_updated_at="2026-12-24T08:05:00+00:00"),
    ]
    mm = _make_mock_mm(pre, post_accounts=post, complete_sequence=[False, True])

    result = await refresh_mod.refresh_monarch_accounts(
        wait=True,
        timeout=30,
        delay=0,
        mm=mm,
    )

    assert result["status"] == "completed"
    assert result["completed"] is True
    assert result["timed_out"] is False
    assert result["polls"] == 2
    assert result["total_accounts"] == 3
    assert result["refreshable_count"] == 1
    assert result["skipped_count"] == 2
    assert result["skipped_by_reason"] == {"manual": 1, "update_required": 1}
    assert result["updated_timestamp_count"] == 1
    assert result["refreshed_accounts"][0]["timestamp_updated"] is True
    assert result["refreshed_accounts"][0]["new_last_updated_at"] == "2026-12-24T08:05:00+00:00"
    mm.request_accounts_refresh.assert_awaited_once_with(["ok-1"])
    assert mm.is_accounts_refresh_complete.await_count == 2


async def test_refresh_dry_run_skips_mutation():
    mm = _make_mock_mm([_make_account("ok-1")])
    result = await refresh_mod.refresh_monarch_accounts(dry_run=True, mm=mm)

    assert result["status"] == "dry_run"
    assert result["completed"] is None
    assert result["timed_out"] is False
    assert result["refreshable_count"] == 1
    mm.request_accounts_refresh.assert_not_awaited()
    mm.is_accounts_refresh_complete.assert_not_awaited()


async def test_refresh_no_wait_triggers_without_polling():
    mm = _make_mock_mm([_make_account("ok-1")])
    result = await refresh_mod.refresh_monarch_accounts(wait=False, mm=mm)

    assert result["status"] == "triggered"
    assert result["completed"] is None
    assert result["timed_out"] is False
    mm.request_accounts_refresh.assert_awaited_once_with(["ok-1"])
    mm.is_accounts_refresh_complete.assert_not_awaited()


def test_refresh_timeout_and_cli_exit_codes(monkeypatch, capsys):
    mm = _make_mock_mm(
        [_make_account("ok-1")],
        post_accounts=[_make_account("ok-1")],
        complete_sequence=[False],
    )
    result = asyncio.run(
        refresh_mod.refresh_monarch_accounts(
            wait=True,
            timeout=0,
            delay=0,
            mm=mm,
        )
    )
    assert result["status"] == "timed_out"
    assert result["completed"] is False
    assert result["timed_out"] is True
    assert result["polls"] == 1

    fake_result = dict(result)
    monkeypatch.setattr(
        refresh_mod,
        "refresh_monarch_accounts",
        AsyncMock(return_value=fake_result),
    )
    monkeypatch.setattr(refresh_mod, "engine", SimpleNamespace(dispose=AsyncMock()))

    code_default = refresh_mod.main([])
    assert code_default == 0
    captured = capsys.readouterr()
    assert "timed_out" in captured.out

    code_strict = refresh_mod.main(["--fail-on-timeout"])
    assert code_strict == 2


async def test_refresh_no_refreshable_accounts():
    mm = _make_mock_mm(
        [_make_account("manual-1", is_manual=True, credential=None, data_provider=None)]
    )
    result = await refresh_mod.refresh_monarch_accounts(mm=mm)

    assert result["status"] == "no_accounts"
    assert result["refreshable_count"] == 0
    assert result["completed"] is None
    mm.request_accounts_refresh.assert_not_awaited()


def test_refresh_cli_json_output_and_error_exit(monkeypatch, capsys):
    fake_result = {
        "status": "completed",
        "total_accounts": 1,
        "refreshable_count": 1,
        "skipped_count": 0,
        "skipped_by_reason": {},
        "refreshed_accounts": [
            {
                "id": "ok-1",
                "display_name": "Checking",
                "institution": "Test Bank",
                "data_provider": "plaid",
                "last_updated_at": "2026-12-23T08:00:00+00:00",
                "new_last_updated_at": "2026-12-24T08:00:00+00:00",
                "timestamp_updated": True,
            }
        ],
        "skipped_accounts": [],
        "completed": True,
        "timed_out": False,
        "elapsed_seconds": 1.25,
        "polls": 1,
        "updated_timestamp_count": 1,
    }
    monkeypatch.setattr(
        refresh_mod,
        "refresh_monarch_accounts",
        AsyncMock(return_value=fake_result),
    )
    monkeypatch.setattr(refresh_mod, "engine", SimpleNamespace(dispose=AsyncMock()))

    assert refresh_mod.main(["--json"]) == 0
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert parsed["status"] == "completed"
    assert parsed["updated_timestamp_count"] == 1

    monkeypatch.setattr(
        refresh_mod,
        "refresh_monarch_accounts",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    assert refresh_mod.main(["--json"]) == 1
    captured_err = capsys.readouterr()
    assert "RuntimeError: boom" in captured_err.err
