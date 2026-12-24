from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from scripts import daily_sync


def test_build_steps_defaults_and_forwarded_flags():
    steps = daily_sync.build_steps(python_executable="/usr/bin/python3")
    assert [s.name for s in steps] == [
        "refresh_accounts",
        "spending",
        "net_worth",
        "investments",
    ]
    assert steps[0].cmd == [
        "/usr/bin/python3",
        str(daily_sync.SCRIPTS_DIR / "refresh_monarch_accounts.py"),
    ]
    assert steps[1].cmd == [
        "/usr/bin/python3",
        str(daily_sync.SCRIPTS_DIR / "spending_report.py"),
        "--save-db",
    ]
    assert steps[2].cmd == [
        "/usr/bin/python3",
        str(daily_sync.SCRIPTS_DIR / "net_worth_report.py"),
        "--save-db",
    ]
    assert steps[3].cmd == [
        "/usr/bin/python3",
        str(daily_sync.SCRIPTS_DIR / "investments_report.py"),
        "--save-db",
    ]

    steps_with_flags = daily_sync.build_steps(
        email="user@example.com",
        debug=True,
        refresh_timeout=180,
        refresh_poll_delay=5,
        fail_on_refresh_timeout=True,
        python_executable="/usr/bin/python3",
    )
    assert steps_with_flags[0].cmd == [
        "/usr/bin/python3",
        str(daily_sync.SCRIPTS_DIR / "refresh_monarch_accounts.py"),
        "--email",
        "user@example.com",
        "--timeout",
        "180",
        "--delay",
        "5",
        "--fail-on-timeout",
        "--debug",
    ]
    for rep_step in steps_with_flags[1:]:
        assert "--save-db" in rep_step.cmd
        assert "--email" in rep_step.cmd
        assert "user@example.com" in rep_step.cmd
        assert "--debug" in rep_step.cmd


def test_run_daily_sync_all_succeed_with_expected_delays():
    calls = []
    sleeps = []

    def fake_runner(cmd, cwd=None, check=False):
        calls.append((cmd, cwd, check))
        return SimpleNamespace(returncode=0)

    steps = daily_sync.build_steps(python_executable="py")
    result = daily_sync.run_daily_sync(
        steps=steps,
        post_refresh_delay=60.0,
        step_delay=15.0,
        runner=fake_runner,
        sleep_fn=sleeps.append,
    )

    assert len(calls) == 4
    assert [c[0] for c in calls] == [s.cmd for s in steps]
    assert all(c[1] == str(daily_sync.REPO_ROOT) and c[2] is False for c in calls)
    assert sleeps == [60.0, 15.0, 15.0]
    assert result["succeeded"] is True
    assert result["failed_steps"] == []
    assert [s["status"] for s in result["steps"]] == ["passed"] * 4


def test_run_daily_sync_continues_on_failure_by_default():
    calls = []
    sleeps = []
    return_codes = [0, 1, 0, 0]

    def fake_runner(cmd, cwd=None, check=False):
        rc = return_codes[len(calls)]
        calls.append(cmd)
        return SimpleNamespace(returncode=rc)

    steps = daily_sync.build_steps(python_executable="py")
    result = daily_sync.run_daily_sync(
        steps=steps,
        post_refresh_delay=60.0,
        step_delay=15.0,
        fail_fast=False,
        runner=fake_runner,
        sleep_fn=sleeps.append,
    )

    assert len(calls) == 4
    assert sleeps == [60.0, 15.0, 15.0]
    assert result["succeeded"] is False
    assert result["failed_steps"] == ["spending"]
    assert [s["status"] for s in result["steps"]] == [
        "passed",
        "failed",
        "passed",
        "passed",
    ]


def test_run_daily_sync_fail_fast_stops_immediately():
    calls = []
    sleeps = []
    return_codes = [0, 1, 0, 0]

    def fake_runner(cmd, cwd=None, check=False):
        rc = return_codes[len(calls)]
        calls.append(cmd)
        return SimpleNamespace(returncode=rc)

    steps = daily_sync.build_steps(python_executable="py")
    result = daily_sync.run_daily_sync(
        steps=steps,
        post_refresh_delay=60.0,
        step_delay=15.0,
        fail_fast=True,
        runner=fake_runner,
        sleep_fn=sleeps.append,
    )

    assert len(calls) == 2
    assert sleeps == [60.0]
    assert result["succeeded"] is False
    assert result["failed_steps"] == ["spending"]
    assert [s["status"] for s in result["steps"]] == [
        "passed",
        "failed",
        "aborted",
        "aborted",
    ]


def test_run_daily_sync_skip_steps_and_validation():
    assert daily_sync.parse_skip_steps(None) == set()
    assert daily_sync.parse_skip_steps(["refresh_accounts, spending", "net_worth"]) == {
        "refresh_accounts",
        "spending",
        "net_worth",
    }
    with pytest.raises(ValueError, match="Unknown step name"):
        daily_sync.parse_skip_steps(["bogus_step"])

    calls = []
    sleeps = []

    def fake_runner(cmd, cwd=None, check=False):
        calls.append(cmd)
        return SimpleNamespace(returncode=0)

    steps = daily_sync.build_steps(python_executable="py")
    result = daily_sync.run_daily_sync(
        steps=steps,
        skip_steps={"refresh_accounts"},
        post_refresh_delay=60.0,
        step_delay=15.0,
        runner=fake_runner,
        sleep_fn=sleeps.append,
    )

    assert len(calls) == 3
    assert sleeps == [15.0, 15.0]
    assert [s["status"] for s in result["steps"]] == [
        "skipped",
        "passed",
        "passed",
        "passed",
    ]


def test_run_daily_sync_dry_run():
    runner = MagicMock()
    sleep_fn = MagicMock()

    steps = daily_sync.build_steps(python_executable="py")
    result = daily_sync.run_daily_sync(
        steps=steps,
        dry_run=True,
        runner=runner,
        sleep_fn=sleep_fn,
    )

    runner.assert_not_called()
    sleep_fn.assert_not_called()
    assert result["dry_run"] is True
    assert result["succeeded"] is True
    assert [s["status"] for s in result["steps"]] == ["dry_run"] * 4


def test_main_cli_exit_codes_and_invalid_args(monkeypatch, capsys):
    monkeypatch.setattr(
        daily_sync,
        "run_daily_sync",
        MagicMock(
            return_value={
                "steps": [
                    {
                        "name": "refresh_accounts",
                        "label": "Refresh Monarch Money Accounts",
                        "command": "py refresh_monarch_accounts.py",
                        "status": "passed",
                        "returncode": 0,
                        "elapsed_seconds": 1.0,
                    }
                ],
                "failed_steps": [],
                "succeeded": True,
                "elapsed_seconds": 1.0,
                "dry_run": False,
            }
        ),
    )
    assert daily_sync.main([]) == 0
    assert "SUCCESS" in capsys.readouterr().out

    monkeypatch.setattr(
        daily_sync,
        "run_daily_sync",
        MagicMock(
            return_value={
                "steps": [
                    {
                        "name": "spending",
                        "label": "Update Spending",
                        "command": "py spending_report.py --save-db",
                        "status": "failed",
                        "returncode": 1,
                        "elapsed_seconds": 0.5,
                    }
                ],
                "failed_steps": ["spending"],
                "succeeded": False,
                "elapsed_seconds": 0.5,
                "dry_run": False,
            }
        ),
    )
    assert daily_sync.main([]) == 1
    assert "FAILED" in capsys.readouterr().out

    assert daily_sync.main(["--skip", "unknown_step"]) == 2
    assert "Unknown step name" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc_info:
        daily_sync.main(["--post-refresh-delay", "-5"])
    assert exc_info.value.code != 0

    with pytest.raises(SystemExit) as exc_info:
        daily_sync.main(["--step-delay", "-1"])
    assert exc_info.value.code != 0
