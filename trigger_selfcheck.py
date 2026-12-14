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
        raise RuntimeError("未能从 Git Credential Manager 取得 GitHub 凭据；没有输出或保存令牌。")
    return token


def slot_for(hour: int) -> datetime:
    now = datetime.now(LOCAL_TZ)
    target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if now < target:
        seconds = (target - now).total_seconds()
        if seconds > 5 * 60:
            raise RuntimeError(f"调用时间过早（距 {hour:02d}:00 还有 {int(seconds)} 秒），拒绝错误时段触发。")
        print(f"等待到北京时间 {hour:02d}:00 再触发。", flush=True)
        time.sleep(seconds)
    elif now - target > timedelta(minutes=30):
        raise RuntimeError(f"已超过北京时间 {hour:02d}:00 三十分钟，拒绝迟到触发。")
    return target


def runs_for_slot(token: str, title: str) -> list[dict]:
    _, data = request(f"{API}/actions/workflows/{WORKFLOW}/runs?event=workflow_dispatch&per_page=100", token)
    return [run for run in data.get("workflow_runs", []) if run.get("display_title") == title]


def find_or_dispatch(token: str, slot_label: str, title: str) -> dict:
    existing = runs_for_slot(token, title)
    if existing:
        return max(existing, key=lambda run: run.get("run_attempt", 1))

    request(
        f"{API}/actions/workflows/{WORKFLOW}/dispatches",
        token,
        method="POST",
        body={"ref": "main", "inputs": {"task": "staged-selfcheck", "slot": slot_label}},
    )
    print(f"已在北京时间 {datetime.now(LOCAL_TZ).isoformat(timespec='seconds')} 触发 {title}。", flush=True)

    deadline = time.monotonic() + 2 * 60
    while time.monotonic() < deadline:
        time.sleep(5)
        existing = runs_for_slot(token, title)
        if existing:
            return max(existing, key=lambda run: run.get("run_attempt", 1))
    raise TimeoutError(f"Actions API 已接受触发请求，但两分钟内没有出现运行记录：{title}")


def await_run(token: str, run: dict, title: str) -> dict:
    run_id = run["id"]
    deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
    last_status = None
    while time.monotonic() < deadline:
        _, current = request(f"{API}/actions/runs/{run_id}", token)
        status = current.get("status")
        if status != last_status:
            print(f"Actions 状态：{status}；{current.get('html_url')}", flush=True)
            last_status = status
        if status == "completed":
            if current.get("conclusion") != "success":
                raise RuntimeError(f"分阶段自检运行失败（{current.get('conclusion')}）：{current.get('html_url')}")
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
                last_reason = f"线上 checked_at 仍不是本时段：{result.get('checked_at')}"
            elif result.get("scope") != "staged":
                last_reason = f"线上 scope 不是 staged：{result.get('scope')}"
            elif not result.get("ok") or any(not stage_map.get(name, {}).get("ok") for name in required):
                last_reason = f"线上分阶段自检未全部通过：{json.dumps(result.get('stages', []), ensure_ascii=False)}"
                raise RuntimeError(last_reason)
            else:
                return result
        except (KeyError, ValueError, URLError, TimeoutError, json.JSONDecodeError) as error:
            last_reason = f"暂时无法读取线上自检结果：{error}"
        time.sleep(POLL_SECONDS)
    raise TimeoutError(last_reason)


def main() -> int:
    parser = argparse.ArgumentParser(description="在指定北京时间时段触发并核实分阶段自检")
    parser.add_argument("--target-hour", type=int, choices=(10, 17))
    parser.add_argument("--check-only", action="store_true", help="只检查 GitHub 凭据与工作流，不触发运行")
    args = parser.parse_args()

    try:
        if args.check_only:
            token = github_token()
            _, workflow = request(f"{API}/actions/workflows/{WORKFLOW}", token)
            if workflow.get("state") != "active":
                raise RuntimeError(f"GitHub 工作流未启用：{workflow.get('state')}")
            print(f"GitHub 凭据与工作流可用：{workflow.get('html_url')}", flush=True)
            return 0
        if args.target_hour is None:
            parser.error("请指定 --target-hour 10 或 17")
        slot = slot_for(args.target_hour)
        slot_label = slot.isoformat(timespec="minutes")
        title = f"staged-selfcheck:{slot_label}"
        token = github_token()
        run = find_or_dispatch(token, slot_label, title)
        run = await_run(token, run, title)
        check = verify_published_result(slot)
        if not check.get("ok"):
            raise RuntimeError(f"线上分阶段自检未通过：{json.dumps(check.get('stages', []), ensure_ascii=False)}")
        print(
            "自检与 Pages 部署通过："
            f"checked_at={check.get('checked_at')}；"
            f"Actions={run.get('html_url')}",
            flush=True,
        )
        return 0 if check.get("ok") else 1
    except (HTTPError, URLError, RuntimeError, TimeoutError, subprocess.SubprocessError) as error:
        # Deliberately do not print request headers, which contain the GitHub token.
        print(f"定时自检触发或核验失败：{error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
