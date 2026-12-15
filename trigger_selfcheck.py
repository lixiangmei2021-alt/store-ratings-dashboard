#!/usr/bin/env python3
"""Dispatch and monitor the dashboard's scheduled staged self-check."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


OWNER = "lixiangmei2021-alt"
REPO = "store-ratings-dashboard"
WORKFLOW = "update-ratings.yml"
API = f"https://api.github.com/repos/{OWNER}/{REPO}"
PAGE_CHECK_URL = "https://lixiangmei2021-alt.github.io/store-ratings-dashboard/data/selfcheck.json"
LOCAL_TZ = timezone(timedelta(hours=8))
POLL_SECONDS = 20
ACTION_TIMEOUT_SECONDS = 35 * 60
PAGE_TIMEOUT_SECONDS = 5 * 60


def request(url: str, token: str, *, method: str = "GET", body: dict | None = None):
    payload = None if body is None else json.dumps(body).encode("utf-8")
    req = Request(
        url,
        data=payload,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "Cache-Control": "no-cache",
        },
    )
    with urlopen(req, timeout=30) as response:
        data = response.read()
        return response.status, json.loads(data) if data else None


def github_token() -> str:
    env = os.environ.copy()
    env["GCM_INTERACTIVE"] = "never"
    result = subprocess.run(
        ["git", "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n",
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        check=False,
    )
    fields = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            fields[key] = value
    token = fields.get("password")
    if result.returncode != 0 or not token:
        raise RuntimeError("Git Credential Manager did not return a GitHub credential; the token was not displayed or saved.")
    return token


def slot_for(hour: int) -> datetime:
    now = datetime.now(LOCAL_TZ)
    target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    return wait_until_slot(target)


def scheduled_slot() -> datetime:
    now = datetime.now(LOCAL_TZ)
    today = now.replace(minute=0, second=0, microsecond=0)
    candidates = [today.replace(hour=10), today.replace(hour=17)]
    return min(candidates, key=lambda candidate: abs((candidate - now).total_seconds()))


def wait_until_slot(target: datetime) -> datetime:
    now = datetime.now(LOCAL_TZ)
    if now < target:
        seconds = (target - now).total_seconds()
        if seconds > 5 * 60:
            raise RuntimeError(f"Invocation was too early; {int(seconds)} seconds remain until the {target.hour:02d}:00 China Standard Time slot.")
        print(f"Waiting for the {target.hour:02d}:00 China Standard Time slot.", flush=True)
        time.sleep(seconds)
    elif now - target > timedelta(minutes=30):
        raise RuntimeError(f"More than 30 minutes late for the {target.hour:02d}:00 China Standard Time slot; refusing stale dispatch.")
    return target


def runs_for_slot(token: str, title: str) -> list[dict]:
    _, data = request(f"{API}/actions/workflows/{WORKFLOW}/runs?event=workflow_dispatch&per_page=100", token)
    return [run for run in data.get("workflow_runs", []) if run.get("display_title") == title]


def find_or_dispatch(token: str, slot_label: str, title: str, scheduled_target: datetime | None = None) -> dict:
    existing = runs_for_slot(token, title)
    if existing:
        return max(existing, key=lambda run: run.get("run_attempt", 1))

    if scheduled_target is not None:
        wait_until_slot(scheduled_target)
    request(
        f"{API}/actions/workflows/{WORKFLOW}/dispatches",
        token,
        method="POST",
        body={"ref": "main", "inputs": {"task": "staged-selfcheck", "slot": slot_label}},
    )
    print(f"Dispatched {title} at {datetime.now(LOCAL_TZ).isoformat(timespec='seconds')}.", flush=True)

    deadline = time.monotonic() + 2 * 60
    while time.monotonic() < deadline:
        time.sleep(5)
        existing = runs_for_slot(token, title)
        if existing:
            return max(existing, key=lambda run: run.get("run_attempt", 1))
    raise TimeoutError(f"Actions API accepted the dispatch, but no run appeared within two minutes: {title}")


def await_run(token: str, run: dict, title: str) -> dict:
    run_id = run["id"]
    deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
    last_status = None
    while time.monotonic() < deadline:
        _, current = request(f"{API}/actions/runs/{run_id}", token)
        status = current.get("status")
        if status != last_status:
            print(f"Actions status: {status}; {current.get('html_url')}", flush=True)
            last_status = status
        if status == "completed":
            if current.get("conclusion") != "success":
                raise RuntimeError(f"Staged self-check Action failed ({current.get('conclusion')}): {current.get('html_url')}")
            return current
        time.sleep(POLL_SECONDS)
    raise TimeoutError(f"等待 Actions 超时：{title}；{run.get('html_url')}")


def verify_published_result(slot: datetime) -> dict:
    deadline = time.monotonic() + PAGE_TIMEOUT_SECONDS
    last_reason = "线上 selfcheck.json 尚未更新"
    while time.monotonic() < deadline:
        try:
            req = Request(PAGE_CHECK_URL, headers={"Cache-Control": "no-cache"})
            with urlopen(req, timeout=20) as response:
                result = json.loads(response.read())
            checked = datetime.fromisoformat(result["checked_at"])
            stage_map = {item.get("scope"): item for item in result.get("stages", [])}
            required = ("page_and_history", "major", "minor")
            if checked.date() != slot.date() or checked < slot - timedelta(minutes=1):
                last_reason = f"Published checked_at is still from a different slot: {result.get('checked_at')}"
            elif result.get("scope") != "staged":
                last_reason = f"Published self-check scope is not staged: {result.get('scope')}"
            elif not result.get("ok") or any(not stage_map.get(name, {}).get("ok") for name in required):
                last_reason = f"Published staged self-check did not pass all stages: {json.dumps(result.get('stages', []))}"
                raise RuntimeError(last_reason)
            else:
                return result
        except (KeyError, ValueError, URLError, TimeoutError, json.JSONDecodeError) as error:
            last_reason = f"Unable to read the published self-check yet: {error}"
        time.sleep(POLL_SECONDS)
    raise TimeoutError(last_reason)


def main() -> int:
    parser = argparse.ArgumentParser(description="Dispatch and verify the staged self-check at a China Standard Time slot")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--scheduled", action="store_true", help="select the nearest 10:00 or 17:00 slot")
    mode.add_argument("--target-hour", type=int, choices=(10, 17))
    mode.add_argument("--run-now", action="store_true", help="dispatch one staged self-check immediately")
    mode.add_argument("--check-only", action="store_true", help="only verify GitHub credentials and workflow; do not dispatch")
    args = parser.parse_args()

    try:
        if args.check_only:
            token = github_token()
            _, workflow = request(f"{API}/actions/workflows/{WORKFLOW}", token)
            if workflow.get("state") != "active":
                raise RuntimeError(f"GitHub 工作流未启用：{workflow.get('state')}")
            print(f"GitHub credential and workflow are available: {workflow.get('html_url')}", flush=True)
            return 0
        scheduled_target = None
        if args.run_now:
            slot = datetime.now(LOCAL_TZ).replace(second=0, microsecond=0)
            slot_label = f"manual-{slot.isoformat(timespec='minutes')}"
        elif args.scheduled:
            slot = scheduled_slot()
            scheduled_target = slot
            slot_label = slot.isoformat(timespec="minutes")
        else:
            slot = slot_for(args.target_hour)
            slot_label = slot.isoformat(timespec="minutes")
        title = f"staged-selfcheck:{slot_label}"
        token = github_token()
        run = find_or_dispatch(token, slot_label, title, scheduled_target=scheduled_target)
        run = await_run(token, run, title)
        check = verify_published_result(slot)
        if not check.get("ok"):
            raise RuntimeError(f"Published staged self-check failed: {json.dumps(check.get('stages', []))}")
        print(
            "SELF_CHECK_OK "
            f"checked_at={check.get('checked_at')} "
            f"Actions={run.get('html_url')}",
            flush=True,
        )
        return 0 if check.get("ok") else 1
    except (HTTPError, URLError, RuntimeError, TimeoutError, subprocess.SubprocessError) as error:
        # Deliberately do not print request headers, which contain the GitHub token.
        print(f"SCHEDULED_SELF_CHECK_FAILED: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
