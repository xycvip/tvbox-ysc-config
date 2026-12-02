#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集江江 TVBox 中文单仓及每条线路的接口统计。"""
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import quote

import requests

BASE = "https://tv.xn--9swa.com/"
LIST_URL = BASE + "data.php?f=api"
STAT_URL = BASE + "apistat.php?u="
OUT = Path(__file__).resolve().parent / "单仓源.json"
SUMMARY = Path(__file__).resolve().parent / "采集摘要.json"
CN_RE = re.compile(r"[\u4e00-\u9fff]")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
    "Accept": "application/json,text/plain,*/*",
    "Referer": BASE + "api.php",
}
CST = timezone(timedelta(hours=8))


def now_cst():
    return datetime.now(CST).isoformat(timespec="seconds")


def group_key(title):
    s = str(title).strip()
    s = re.sub(r"[- _]?(备用|备份|备)\s*\d*$", "", s)
    s = re.sub(r"[- _]?备[一二三四五]$", "", s)
    s = re.sub(r"[- _]?(主站|主)$", "", s)
    if "-" in s:
        s = s.split("-", 1)[0].strip() or s
    s = re.sub(r"(专线|线路)\s*\d+$", "", s)
    return s.strip()


def line_label(title, brand):
    suffix = str(title)[len(brand):]
    suffix = re.sub(r"^[\s\-–—_·/|]+", "", suffix).strip()
    return suffix or "默认线路"


def classify_lines(lines):
    # 网站明确标注主/主站时，以明确主线路为准；否则保留源列表第一条为默认主线路。
    explicit = [i for i, x in enumerate(lines) if re.search(r"(?:^|[- _])主(?:站)?$", x["source_name"])]
    primary_index = explicit[0] if explicit else 0
    for i, line in enumerate(lines):
        line["is_primary"] = i == primary_index
        line["role"] = "主" if i == primary_index else "备用"
    return primary_index


def get_json(session, url, label, retries=2):
    last_error = None
    for attempt in range(retries + 1):
        try:
            response = session.get(url, timeout=(15, 75))
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("返回内容不是 JSON 对象")
            return data
        except Exception as exc:
            last_error = str(exc)
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    return {"ok": False, "error": last_error, "_request": label}


def fetch_stats(url):
    with requests.Session() as session:
        session.headers.update(HEADERS)
        result = get_json(session, STAT_URL + quote(url, safe=""), url)
        return url, result


def main():
    session = requests.Session()
    session.headers.update(HEADERS)
    response = session.get(LIST_URL, timeout=(15, 45))
    response.raise_for_status()
    payload = response.json()
    source_rows = payload.get("single")
    if not isinstance(source_rows, list):
        raise RuntimeError("data.php?f=api 未返回 single 数组")

    groups = {}
    chinese_line_count = 0
    for row in source_rows:
        if not isinstance(row, list) or len(row) < 2:
            continue
        source_name, url = str(row[0]).strip(), str(row[1]).strip()
        if not CN_RE.search(source_name) or not url:
            continue
        chinese_line_count += 1
        brand = group_key(source_name)
        groups.setdefault(brand, []).append({
            "source_name": source_name,
            "label": line_label(source_name, brand),
            "url": url,
        })

    # 每条主/备用线路分别查询统计，避免把备用地址的统计误套到主线路上。
    urls = list(dict.fromkeys(line["url"] for rows in groups.values() for line in rows))
    print(f"[列表] 原始单仓线路 {len(source_rows)} 条；中文线路 {chinese_line_count} 条；归并后 {len(groups)} 个单仓")
    print(f"[统计] 准备查询 {len(urls)} 个不同接口地址")

    stats_by_url = {}
    failures = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {pool.submit(fetch_stats, url): url for url in urls}
        for future in as_completed(futures):
            url = futures[future]
            try:
                _, result = future.result()
            except Exception as exc:
                result = {"ok": False, "error": str(exc)}
            stats_by_url[url] = result
            if not result.get("ok"):
                failures.append({"url": url, "error": result.get("error", "统计失败")})
            print(f"[统计] {'成功' if result.get('ok') else '失败'} {url}")

    items = []
    success_lines = 0
    for brand, lines in groups.items():
        primary_index = classify_lines(lines)
        for line in lines:
            stats = stats_by_url.get(line["url"], {"ok": False, "error": "未取得统计"})
            line["stats"] = {
                "ok": bool(stats.get("ok")),
                "kind": stats.get("kind"),
                "site_count": stats.get("sites"),
                "live_count": stats.get("lives"),
                "cloud_count": stats.get("pan"),
                "fetch_timestamp": stats.get("fetch"),
                "captured_at": datetime.fromtimestamp(int(stats["fetch"]), CST).isoformat(timespec="seconds")
                               if stats.get("fetch") else None,
                "error": stats.get("error") if not stats.get("ok") else None,
                "raw": stats,
            }
            if stats.get("ok"):
                success_lines += 1

        primary = lines[primary_index]
        items.append({
            "name": brand,
            "main_url": primary["url"],
            "backup_urls": [line["url"] for i, line in enumerate(lines) if i != primary_index],
            "site_count": primary["stats"]["site_count"],
            "live_count": primary["stats"]["live_count"],
            "cloud_count": primary["stats"]["cloud_count"],
            "captured_at": primary["stats"]["captured_at"],
            "lines": lines,
            "raw_source_rows": [[line["source_name"], line["url"]] for line in lines],
        })

    captured_at = now_cst()
    output = {
        "source": {
            "page": BASE + "api.php",
            "list_api": LIST_URL,
            "stats_api": STAT_URL + "{url_encoded}",
        },
        "captured_at": captured_at,
        "filter": "只收录名称中至少含一个汉字的单仓",
        "summary": {
            "source_line_count": len(source_rows),
            "chinese_line_count": chinese_line_count,
            "unique_single_count": len(items),
            "stats_success_count": success_lines,
            "stats_failure_count": len(urls) - sum(1 for x in stats_by_url.values() if x.get("ok")),
        },
        "items": items,
        "failed_stats": failures,
    }
    OUT.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    SUMMARY.write_text(json.dumps(output["summary"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("\n========== 采集汇总 ==========")
    print(json.dumps(output["summary"], ensure_ascii=False))
    print(f"[输出] {OUT}")
    if not success_lines:
        raise RuntimeError("所有统计请求均失败；已输出线路清单和失败原因，但不应发布为完整统计数据")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        raise
