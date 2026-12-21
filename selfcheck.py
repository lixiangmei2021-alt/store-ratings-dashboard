#!/usr/bin/env python3
"""Self-check for the store ratings dashboard.

Verifies the selected products and countries:
  1. Google Play / App Store URLs are the canonical per-country links.
  2. The links do not redirect to a different storefront.
  3. Ratings and counts embedded in the page match the live store pages.
  4. index.html and data/history.json match data/latest.json.

Exit code 1 when any hard error is found. Writes data/selfcheck.json.
"""
from __future__ import annotations

import json
import argparse
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime

import update_ratings as U

SELFCHECK_JSON = U.DATA_DIR / "selfcheck.json"
INDEX_HTML = U.ROOT / "index.html"
RATING_TOLERANCE = 0.001


class Report:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.checked_links = 0
        self.checked_live = 0
        self.checked_page_rows = 0

    def error(self, message: str) -> None:
        self.errors.append(message)

    def warn(self, message: str) -> None:
        self.warnings.append(message)

    @property
    def ok(self) -> bool:
        return not self.errors


def fetch_page(url: str, retries: int = 3, timeout: int = 30) -> tuple[bytes | None, str, str | None]:
    """Fetch a page and also return the final URL after redirects."""
    last_error = None
    for attempt in range(retries):
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": U.USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Cache-Control": "no-cache",
                "Pragma": "no-cache",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read(), response.geturl(), None
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt + 1 < retries:
                time.sleep(1.2 * (attempt + 1))
    return None, url, last_error


def normalize_name(value: str) -> str:
    return re.sub(r"[\s\u00a0]+", " ", value or "").strip().casefold()


def android_id(game: dict, cc: str) -> str:
    return game["ru_android"] if cc == "RU" else game["android"]


def check_google_link(game: dict, cc: str, item: dict, report: Report) -> str | None:
    url = item.get("google_url") or ""
    if not U.market_available(game, "google", cc):
        if url:
            report.error(f"{game['name']} {cc} Google Play 不应有商店链接：{url}")
        return None
    expected = U.google_url(android_id(game, cc), cc)
    report.checked_links += 1
    if url != expected:
        report.error(f"{game['name']} {cc} Google Play 链接不正确：{url}（应为 {expected}）")
        return expected
    return url


def check_google_count_text(game: dict, cc: str, item: dict, report: Report) -> None:
    stored = item.get("google") or {}
    count_text = stored.get("rating_count_text")
    stored_count = stored.get("rating_count")
    if not count_text or stored_count is None:
        return
    parsed_count = U.parse_count(count_text)
    if parsed_count is not None and int(stored_count) != parsed_count:
        report.error(
            f"{game['name']} {cc} Google Play 评价条数解析不一致："
            f"{count_text!r} 应为 {parsed_count}，表内为 {stored_count}"
        )


def check_apple_link(game: dict, cc: str, item: dict, report: Report) -> str | None:
    url = item.get("apple_url")
    report.checked_links += 1
    if not U.market_available(game, "apple", cc):
        if url:
            report.error(f"{game['name']} {cc} App Store 不应有商店链接：{url}")
        if (item.get("apple") or {}).get("available"):
            report.error(f"{game['name']} {cc} App Store 不应标记为可用")
        return None
    if not url:
        report.error(f"{game['name']} {cc} 缺少 App Store 链接")
        return None
    expected_cc = U.APPLE_CC.get(cc, cc.lower())
    parts = urllib.parse.urlsplit(url)
    segments = [segment for segment in parts.path.split("/") if segment]
    if parts.netloc != "apps.apple.com":
        report.error(f"{game['name']} {cc} App Store 链接域名不正确：{url}")
    elif not segments or segments[0] != expected_cc:
        report.error(f"{game['name']} {cc} App Store 链接国家不正确：{url}（应为 /{expected_cc}/）")
    else:
        last = segments[-1]
        if not last.startswith(f"id{game['ios_id']}"):
            report.error(f"{game['name']} {cc} App Store 链接 app id 不正确：{url}")
        slug = segments[2] if len(segments) > 2 else ""
        if slug and slug != game["ios_slug"]:
            report.warn(f"{game['name']} {cc} App Store 链接 slug 为 {slug}")
    return url


def check_google_live(
    game: dict,
    cc: str,
    item: dict,
    url: str | None,
    report: Report,
    verify_rating: bool = True,
) -> None:
    if not U.market_available(game, "google", cc) or not url:
        return
    stored = item.get("google") or {}
    stored_rating = U.r1(stored.get("rating"))
    stored_count = stored.get("rating_count")
    if verify_rating and stored.get("stale"):
        report.error(f"{game['name']} {cc} Google Play 使用了上次的旧数据")
    body, final_url, error = fetch_page(url)
    report.checked_live += 1
    if body is None:
        if not verify_rating:
            report.error(f"{game['name']} {cc} Google Play 链接无法打开（{error}）")
        elif stored_rating is None:
            report.warn(f"{game['name']} {cc} Google Play 打不开（{error}），表内为暂无评分")
        else:
            report.error(f"{game['name']} {cc} Google Play 打不开（{error}），但表内有评分 {stored_rating}")
        return
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(final_url).query)
    gl = (query.get("gl") or [""])[0]
    if gl and gl != U.GL.get(cc, cc):
        report.error(f"{game['name']} {cc} Google Play 跳转到了 {gl} 区：{final_url}")
    record = U.parse_gplay(body)
    title = (record.get("title") or "").strip()
    title_aliases = [game["name"], *game.get("google_title_aliases", [])]
    suspicious = bool(title) and not any(normalize_name(alias) in normalize_name(title) for alias in title_aliases)
    if suspicious:
        time.sleep(4)
        body, final_url, error = fetch_page(url)
        if body is not None:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(final_url).query)
            gl = (query.get("gl") or [""])[0]
            record = U.parse_gplay(body)
            title = (record.get("title") or "").strip()
            suspicious = bool(title) and not any(normalize_name(alias) in normalize_name(title) for alias in title_aliases)
    if not record.get("ok") and verify_rating:
        report.error(f"{game['name']} {cc} Google Play 页面解析失败：{record.get('error')}")
        return
    if suspicious:
        report.error(f"{game['name']} {cc} Google Play 链接指向其他应用：{title}")
        return
    if not verify_rating:
        if not title:
            report.error(f"{game['name']} {cc} Google Play 页面未能确认应用标题")
        return
    live_rating = U.r1(record.get("rating"))
    live_count = record.get("rating_count")
    if live_rating != stored_rating:
        first_rating = live_rating
        first_count = live_count
        time.sleep(2)
        confirm_body, confirm_url, confirm_error = fetch_page(url)
        report.checked_live += 1
        confirmed = False
        confirmed_rating = None
        confirmed_count = None
        if confirm_body is not None:
            confirm_query = urllib.parse.parse_qs(urllib.parse.urlsplit(confirm_url).query)
            confirm_gl = (confirm_query.get("gl") or [""])[0]
            confirm_record = U.parse_gplay(confirm_body)
            confirm_title = (confirm_record.get("title") or "").strip()
            confirm_suspicious = bool(confirm_title) and not any(
                normalize_name(alias) in normalize_name(confirm_title) for alias in title_aliases
            )
            if confirm_gl and confirm_gl != U.GL.get(cc, cc):
                report.error(f"{game['name']} {cc} Google Play 复核跳转到了 {confirm_gl} 区：{confirm_url}")
            elif confirm_record.get("ok") and not confirm_suspicious:
                confirmed = True
                confirmed_rating = U.r1(confirm_record.get("rating"))
                confirmed_count = confirm_record.get("rating_count")
        if confirmed and confirmed_rating == stored_rating:
            live_rating = confirmed_rating
            live_count = confirmed_count
            report.warn(
                f"{game['name']} {cc} Google Play 首次读取为 {first_rating}（{first_count or 0} 条），"
                f"复核与表内 {stored_rating} 一致；采用复核结果"
            )
        else:
            confirmation_text = (
                f"复核 {confirmed_rating}（{confirmed_count or 0} 条）"
                if confirmed
                else f"复核未能读取（{confirm_error or '页面内容无法确认'}）"
            )
            report.error(
                f"{game['name']} {cc} Google Play 评分不一致：表内 {stored_rating}，"
                f"首次 {first_rating}（{first_count or 0} 条），{confirmation_text}"
            )
    if stored_count is not None and live_count is not None and int(stored_count) != int(live_count):
        report.warn(
            f"{game['name']} {cc} Google Play 评价条数已变化：表内 {stored_count}，实际 {live_count}"
        )
    if (live_rating is None) != (live_count is None):
        report.error(f"{game['name']} {cc} Google Play 评分与条数不成对：{live_rating}/{live_count}")


def apple_lookup_rating(game: dict, cc: str) -> dict | None:
    lookup_url = (
        "https://itunes.apple.com/lookup?bundleId="
        f"{urllib.parse.quote(game['ios_bundle'])}&country={urllib.parse.quote(U.APPLE_CC.get(cc, cc.lower()))}&entity=software"
    )
    body, _meta = U.fetch(lookup_url, retries=2, timeout=20)
    if body is None:
        return None
    try:
        record = U.parse_apple(body)
    except Exception:
        return None
    return record if record.get("ok") and record.get("available") else None


def validate_apple_lookup_result(game: dict, cc: str, record: dict, report: Report) -> bool:
    """Confirm an official Lookup fallback resolves to the expected app and storefront."""
    errors_before = len(report.errors)
    if str(record.get("track_id") or "") != str(game["ios_id"]):
        report.error(
            f"{game['name']} {cc} App Store Lookup app id 不正确："
            f"{record.get('track_id')}（应为 {game['ios_id']}）"
        )
    if (record.get("bundle_id") or "").casefold() != game["ios_bundle"].casefold():
        report.error(
            f"{game['name']} {cc} App Store Lookup bundle id 不正确："
            f"{record.get('bundle_id')}（应为 {game['ios_bundle']}）"
        )
    track_name = (record.get("track_name") or "").strip()
    if not track_name or normalize_name(game["name"]) not in normalize_name(track_name):
        report.error(f"{game['name']} {cc} App Store Lookup 指向其他应用：{track_name or '无应用名称'}")
    track_url = record.get("url") or ""
    parts = urllib.parse.urlsplit(track_url)
    segments = [segment for segment in parts.path.split("/") if segment]
    expected_cc = U.APPLE_CC.get(cc, cc.lower())
    if parts.netloc != "apps.apple.com" or not segments or segments[0] != expected_cc:
        report.error(f"{game['name']} {cc} App Store Lookup 区域不正确：{track_url or '缺少商店链接'}")
    return len(report.errors) == errors_before


def apple_page_name(body: bytes) -> str | None:
    source = body.decode("utf-8", errors="ignore")
    match = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', source)
    if match:
        return U.html.unescape(match.group(1)).strip()
    match = re.search(r'<title>([^<]+)</title>', source)
    if match:
        return U.html.unescape(match.group(1)).split(" on the App Store")[0].strip()
    return None


def check_apple_live(
    game: dict,
    cc: str,
    item: dict,
    url: str | None,
    report: Report,
    verify_rating: bool = True,
) -> None:
    if not U.market_available(game, "apple", cc):
        apple = item.get("apple") or {}
        if apple.get("available"):
            report.error(f"{game['name']} {cc} App Store 不应标记为可用")
        if U.r1(apple.get("rating")) is not None or apple.get("rating_count") is not None:
            report.error(f"{game['name']} {cc} App Store 未上架却包含评分数据")
        return
    if not url:
        return
    stored = item.get("apple") or {}
    stored_rating = U.r1(stored.get("rating"))
    stored_count = stored.get("rating_count")
    if verify_rating and stored.get("stale"):
        report.error(f"{game['name']} {cc} App Store 使用了上次的旧数据")
    expected_cc = U.APPLE_CC.get(cc, cc.lower())
    body = final_url = error = None
    for attempt in range(2):
        body, final_url, error = fetch_page(url, retries=1)
        report.checked_live += 1
        if body is None:
            break
        segments = [segment for segment in urllib.parse.urlsplit(final_url).path.split("/") if segment]
        name = apple_page_name(body)
        wrong_store = bool(segments) and segments[0] != expected_cc
        wrong_app = bool(name) and normalize_name(game["name"]) not in normalize_name(name)
        if (wrong_store or wrong_app) and attempt == 0:
            time.sleep(6)
            continue
        break
    if body is None:
        if error and "429" in error:
            fallback = apple_lookup_rating(game, cc)
            if fallback:
                if not validate_apple_lookup_result(game, cc, fallback, report):
                    return
                report.warn(
                    f"{game['name']} {cc} App Store 页面被限流（HTTP 429）；"
                    "已用 Apple Lookup 核对地区、应用和评分"
                )
                if not verify_rating:
                    return
                live_rating = U.r1(fallback.get("rating"))
                live_count = fallback.get("rating_count")
                if live_rating != stored_rating:
                    report.error(
                        f"{game['name']} {cc} App Store 评分不一致：表内 {stored_rating}，实际 {live_rating}"
                        f"（{live_count or 0} 条；Apple Lookup）"
                    )
                elif stored_count is not None and live_count is not None and int(stored_count) != int(live_count):
                    report.warn(
                        f"{game['name']} {cc} App Store 评价条数已变化：表内 {stored_count}，实际 {live_count}"
                    )
                return
        if not verify_rating:
            report.error(f"{game['name']} {cc} App Store 链接无法打开（{error}）")
        elif stored_rating is None:
            report.error(f"{game['name']} {cc} App Store 打不开（{error}），Apple Lookup 也未能确认该区上架")
        else:
            report.error(
                f"{game['name']} {cc} App Store 打不开（{error}），"
                f"Apple Lookup 也未能确认该区上架；表内有评分 {stored_rating}"
            )
        return
    segments = [segment for segment in urllib.parse.urlsplit(final_url).path.split("/") if segment]
    is_app_page = len(segments) >= 2 and segments[1] == "app"
    if not is_app_page:
        report.error(f"{game['name']} {cc} App Store 链接未打开应用页（{final_url}）")
        return
    if segments[0] != expected_cc:
        report.error(f"{game['name']} {cc} App Store 跳转到了 {segments[0]} 区：{final_url}")
    name = apple_page_name(body)
    if name and normalize_name(game["name"]) not in normalize_name(name):
        report.error(f"{game['name']} {cc} App Store 链接指向其他应用：{name}")
        return
    if not verify_rating:
        if not name:
            report.warn(f"{game['name']} {cc} App Store 页面无法确认应用标题")
        return
    page = U.parse_apple_page(body)
    live_rating = U.r1(page.get("rating"))
    live_count = page.get("rating_count")
    if page.get("rating") is None:
        fallback = apple_lookup_rating(game, cc)
        if fallback and U.r1(fallback.get("rating")) is not None:
            live_rating = U.r1(fallback.get("rating"))
            live_count = fallback.get("rating_count")
            report.warn(f"{game['name']} {cc} App Store 页面未解析到评分，改用接口核对")
        else:
            live_rating = None
            live_count = 0
    if live_rating != stored_rating:
        report.error(
            f"{game['name']} {cc} App Store 评分不一致：表内 {stored_rating}，实际 {live_rating}"
            f"（{live_count or 0} 条）"
        )
    elif stored_count is not None and live_count is not None and int(stored_count) != int(live_count):
        report.warn(f"{game['name']} {cc} App Store 评价条数已变化：表内 {stored_count}，实际 {live_count}")


def extract_page_data(report: Report) -> dict | None:
    if not INDEX_HTML.exists():
        report.error("index.html 不存在")
        return None
    source = INDEX_HTML.read_text(encoding="utf-8")
    marker = "const DATA = "
    index = source.find(marker)
    if index < 0:
        report.error("index.html 中找不到内嵌的 DATA")
        return None
    start = index + len(marker)
    depth = 0
    in_string = False
    escaped = False
    end = -1
    for position in range(start, len(source)):
        char = source[position]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                end = position + 1
                break
    if end < 0:
        report.error("index.html 内嵌 DATA 的 JSON 不完整")
        return None
    try:
        return json.loads(source[start:end])
    except Exception as exc:
        report.error(f"index.html 内嵌 DATA 解析失败：{exc}")
        return None


def check_page(expected: dict, report: Report) -> None:
    page = extract_page_data(report)
    if page is None:
        return
    if page.get("updated_at") != expected["fetched_at"]:
        report.error(f"页面更新时间 {page.get('updated_at')} 与数据 {expected['fetched_at']} 不一致")
    products = {product.get("key"): product for product in page.get("products") or []}
    for game in U.GAMES:
        key = game["key"]
        product = products.get(key)
        if not product:
            report.error(f"页面缺少产品 {game['name']}")
            continue
        expected_rows = {row["country"]: row for row in expected["rows"][key]}
        rows = product.get("rows") or []
        if [row.get("country") for row in rows] != [*game["countries"], "RU"]:
            report.error(f"{game['name']} 页面地区顺序或数量不正确")
        for row in rows:
            report.checked_page_rows += 1
            cc = row.get("country")
            base = expected_rows.get(cc)
            if base is None:
                report.error(f"{game['name']} 页面出现未知地区 {cc}")
                continue
            if row.get("google_url") != base["google_url"]:
                report.error(f"{game['name']} {cc} 页面 Google Play 链接与数据不一致：{row.get('google_url')}")
            if row.get("apple_url") != base["apple_url"]:
                report.error(f"{game['name']} {cc} 页面 App Store 链接与数据不一致：{row.get('apple_url')}")
            if row.get("google_unavailable") != base["google_unavailable"]:
                report.error(f"{game['name']} {cc} Google Play 上架状态与数据不一致")
            if row.get("ios_unavailable") != base["ios_unavailable"]:
                report.error(f"{game['name']} {cc} App Store 上架状态与数据不一致")
            if row.get("google_rating") != base["google_rating"]:
                report.error(f"{game['name']} {cc} 页面谷歌评分 {row.get('google_rating')} 与数据 {base['google_rating']} 不一致")
            if row.get("ios_rating") != base["ios_rating"]:
                report.error(f"{game['name']} {cc} 页面 iOS 评分 {row.get('ios_rating')} 与数据 {base['ios_rating']} 不一致")
            if row.get("google_count") != base["google_count"]:
                report.error(f"{game['name']} {cc} 页面谷歌条数 {row.get('google_count')} 与数据 {base['google_count']} 不一致")
            if row.get("ios_count") != base["ios_count"]:
                report.error(f"{game['name']} {cc} 页面 iOS 条数 {row.get('ios_count')} 与数据 {base['ios_count']} 不一致")
            if row.get("rating_updated_at") != base["rating_updated_at"]:
                report.error(f"{game['name']} {cc} 页面评分更新时间与地区数据不一致")


def check_history(expected: dict, report: Report) -> None:
    history = U.load_history()
    if not history:
        report.error("历史记录为空")
        return
    last = history[-1]
    if last.get("at") != expected["fetched_at"]:
        report.warn(f"最后一条历史 {last.get('at')} 与最新数据 {expected['fetched_at']} 不一致")
    ratings = last.get("ratings") or {}
    for game in U.GAMES:
        key = game["key"]
        snapshot = ratings.get(key) or {}
        rows = {row["country"]: row for row in expected["rows"][key]}
        for row in rows.values():
            values = snapshot.get(row["country"])
            history_values = [
                row["history_google_rating"], row["history_google_count"],
                row["history_ios_rating"], row["history_ios_count"],
            ]
            if values != history_values:
                report.error(f"{game['name']} {row['country']} 历史快照与最新数据不一致：{values}")


def build_expected(latest: dict) -> dict:
    expected = {"fetched_at": latest["fetched_at"], "rows": {}}
    for game in U.GAMES:
        key = game["key"]
        gdata = latest["games"][key]
        rows = []
        for cc in [*game["countries"], "RU"]:
            item = gdata["ru"] if cc == "RU" else gdata["countries"][cc]
            rows.append(
                {
                    "country": cc,
                    "google_rating": U.display_rating(item, "google"),
                    "google_count": U.display_count(item, "google"),
                    "ios_rating": U.display_rating(item, "apple"),
                    "ios_count": U.display_count(item, "apple"),
                    "history_google_rating": U.get_rating(item, "google"),
                    "history_google_count": U.get_count(item, "google"),
                    "history_ios_rating": U.get_rating(item, "apple"),
                    "history_ios_count": U.get_count(item, "apple"),
                    "google_url": item.get("google_url"),
                    "apple_url": item.get("apple_url"),
                    "google_unavailable": not U.market_available(game, "google", cc),
                    "ios_unavailable": not U.market_available(game, "apple", cc),
                    "rating_updated_at": item.get("rating_updated_at", latest["fetched_at"]),
                }
            )
        expected["rows"][key] = rows
    return expected


def check_live_scope(scope: str, latest: dict, report: Report, verify_ratings: bool) -> dict:
    before_errors = len(report.errors)
    before_warnings = len(report.warnings)
    before_links = report.checked_links
    before_live = report.checked_live
    for game in U.GAMES:
        countries = U.countries_for_scope(game, scope)
        if scope != "minor":
            countries = [*countries, "RU"]
        gdata = latest["games"][game["key"]]
        for cc in countries:
            item = gdata["ru"] if cc == "RU" else gdata["countries"][cc]
            google_url = check_google_link(game, cc, item, report)
            apple_url = check_apple_link(game, cc, item, report)
            if verify_ratings:
                check_google_count_text(game, cc, item, report)
            check_google_live(game, cc, item, google_url, report, verify_rating=verify_ratings)
            check_apple_live(game, cc, item, apple_url, report, verify_rating=verify_ratings)
    return {
        "scope": scope,
        "check_type": "links_and_ratings" if verify_ratings else "links_only",
        "ok": len(report.errors) == before_errors,
        "links_checked": report.checked_links - before_links,
        "live_pages_checked": report.checked_live - before_live,
        "errors": report.errors[before_errors:],
        "warnings": report.warnings[before_warnings:],
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="核对看板数据、地区链接与商店评分")
    parser.add_argument(
        "--scope",
        choices=("major", "minor", "all", "staged"),
        default="all",
        help="major=各产品重点地区；minor=AOO/WAO小国链接；all=全地区；staged=重点地区成功后再查小国链接",
    )
    args = parser.parse_args()
    started = datetime.now(U.TZ)
    report = Report()
    if not U.LATEST_JSON.exists():
        print("缺少 data/latest.json")
        return 1
    latest = json.loads(U.LATEST_JSON.read_text(encoding="utf-8"))
    expected = build_expected(latest)
    stage_results = []
    preflight_errors = len(report.errors)
    preflight_warnings = len(report.warnings)
    check_page(expected, report)
    check_history(expected, report)
    stage_results.append(
        {
            "scope": "page_and_history",
            "check_type": "local_consistency",
            "ok": len(report.errors) == preflight_errors,
            "errors": report.errors[preflight_errors:],
            "warnings": report.warnings[preflight_warnings:],
        }
    )

    if report.ok:
        scopes = [("major", True), ("minor", False)] if args.scope == "staged" else [(args.scope, args.scope != "minor")]
        for scope, verify_ratings in scopes:
            stage = check_live_scope(scope, latest, report, verify_ratings)
            stage_results.append(stage)
            if args.scope == "staged" and scope == "major" and not stage["ok"]:
                stage_results.append({"scope": "minor", "check_type": "links_only", "ok": False, "skipped": "重点地区自检未通过"})
                break
    elif args.scope == "staged":
        stage_results.append({"scope": "major", "check_type": "links_and_ratings", "ok": False, "skipped": "页面或历史一致性预检未通过"})
        stage_results.append({"scope": "minor", "check_type": "links_only", "ok": False, "skipped": "页面或历史一致性预检未通过"})

    result = {
        "scope": args.scope,
        "checked_at": datetime.now(U.TZ).isoformat(timespec="seconds"),
        "data_updated_at": latest["fetched_at"],
        "duration_seconds": round((datetime.now(U.TZ) - started).total_seconds(), 1),
        "ok": report.ok,
        "links_checked": report.checked_links,
        "live_pages_checked": report.checked_live,
        "page_rows_checked": report.checked_page_rows,
        "stages": stage_results,
        "errors": report.errors,
        "warnings": report.warnings,
    }
    U.atomic_json(SELFCHECK_JSON, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
