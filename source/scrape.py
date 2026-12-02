#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集中文单仓，检测线路并生成优雅的站源看板。"""
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

import requests
from pypinyin import lazy_pinyin, Style

BASE = "https://tv.xn--9swa.com/"
LIST_URL = BASE + "data.php?f=api"
ROOT = Path(__file__).resolve().parent.parent
SOURCE_DIR = Path(__file__).resolve().parent
OUT = SOURCE_DIR / "api.json"
STATUS_OUT = SOURCE_DIR / "status.json"
README = SOURCE_DIR / "README.md"
CN_RE = re.compile(r"[\u4e00-\u9fff]")
SUFFIX_RE = re.compile(r"[- _]*(?:备用|备份|备|主站|主)(?:[- _]*[0-9一二三四五六七八九十]*)$", re.I)
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
    "Accept": "application/json,text/plain,*/*",
    "Referer": BASE + "api.php",
}
TIMEOUT = (5, 8)


def base_name(source_name):
    name = str(source_name).strip()
    name = SUFFIX_RE.sub("", name).strip(" -_·")
    return re.sub(r"[- _](?:备用|备份|备|主站|主).*?$", "", name).strip()


def short_name(full_name):
    chinese = "".join(CN_RE.findall(full_name))
    if not chinese:
        return ""
    return chinese if len(chinese) == 3 else chinese[:2]


def make_id(name):
    return "".join(lazy_pinyin(name, style=Style.NORMAL, errors=lambda chars: list(chars))).lower()


def valid_url(value):
    value = str(value).strip()
    parsed = urlparse(value)
    return value if parsed.scheme in ("http", "https") and parsed.netloc else ""


def check_line(source_name, url):
    started = time.perf_counter()
    try:
        response = requests.get(url, headers=HEADERS, timeout=TIMEOUT, stream=True, allow_redirects=True)
        elapsed = round((time.perf_counter() - started) * 1000)
        code = response.status_code
        response.close()
        return {
            "name": source_name, "url": url, "latency_ms": elapsed,
            "status_code": code, "available": 200 <= code < 400,
        }
    except requests.RequestException as exc:
        elapsed = round((time.perf_counter() - started) * 1000)
        return {
            "name": source_name, "url": url, "latency_ms": None,
            "status_code": None, "available": False,
            "error": str(exc).splitlines()[0][:120],
        }


def badge(label, value, color):
    return f"https://img.shields.io/badge/{quote(label, safe='')}-{quote(str(value), safe='')}-{color}?style=for-the-badge"


def ms(value):
    return f"{round(value)} ms" if value is not None else "—"


def build_readme(data, checked_at):
    sources = data["sources"]
    lines = data["lines"]
    available = [x for x in lines if x["available"]]
    failed = [x for x in lines if not x["available"]]
    source_total = len(sources)
    line_total = len(lines)
    availability = round(len(available) * 100 / line_total) if line_total else 0
    valid_latencies = [x["latency_ms"] for x in available if x["latency_ms"] is not None]
    avg_latency = round(sum(valid_latencies) / len(valid_latencies)) if valid_latencies else None
    fastest = min(valid_latencies, default=None)
    protected_sources = sum(1 for x in sources if x["line_count"] > 1)
    backup_total = sum(max(0, x["line_count"] - 1) for x in sources)

    # 排名对象是站源：先看可用率，再看最快线路和平均响应；线路数只作辅助参考。
    source_ranked = sorted(
        sources,
        key=lambda x: (
            -(x["available_count"] / max(1, x["line_count"])),
            x["best_latency_ms"] if x["best_latency_ms"] is not None else 10**9,
            x["avg_latency_ms"] if x["avg_latency_ms"] is not None else 10**9,
            -x["line_count"],
            x["name"],
        ),
    )
    line_map = {}
    for line in lines:
        line_map.setdefault(line["name"], []).append(line)
    for own in line_map.values():
        own.sort(key=lambda x: x.get("line_no", 999))

    badges = [
        f"![站源数量]({badge('收录站源', source_total, 'blue')})",
        f"![线路总数]({badge('可用线路', line_total, 'informational')})",
        f"![可用率]({badge('线路可用率', str(availability) + '%', 'brightgreen' if availability >= 80 else 'orange' if availability >= 50 else 'red')})",
        f"![更新时间]({badge('北京时间', checked_at, 'blueviolet')})",
    ]
    if fastest is not None:
        badges.append(f"![最快响应]({badge('最快响应', ms(fastest), 'success')})")

    source_cards = []
    for rank, source in enumerate(source_ranked, 1):
        source["rank"] = rank
        medal = "🥇" if rank == 1 else "🥈" if rank == 2 else "🥉" if rank == 3 else f"{rank:02d}"
        own = line_map.get(source["name"], [])
        route_details = []
        for line in own:
            role = "主线路" if line.get("line_no") == 1 else f"备用线路 {line.get('line_no', 1) - 1}"
            state = f"🟢 {ms(line.get('latency_ms'))}" if line["available"] else "🔴 连接失败"
            route_details.append(f"- **{role}** · {state} · [打开线路]({line['url']})")
        route_text = "\n".join(route_details) if route_details else "- 暂无可用线路"
        source_cards.append(
            f"<details>\n"
            f"<summary>{medal}　<strong>{source['name']}</strong>　·　最快 {ms(source['best_latency_ms'])}　·　"
            f"平均 {ms(source['avg_latency_ms'])}　·　{source['available_count']}/{source['line_count']} 条可用</summary>\n\n"
            f"{route_text}\n\n"
            f"</details>"
        )

    top_three = source_ranked[:3]
    top_text = "　　".join(
        f"**{['🥇','🥈','🥉'][i]} {item['name']}** · {ms(item['best_latency_ms'])}"
        for i, item in enumerate(top_three)
    ) if top_three else "暂无可推荐站源"

    return "\n".join([
        "# ✨ 江江 · 影视站源精选看板",
        "",
        "<div align=\"center\">",
        "",
        "**好源常新，好线路常快。**",
        "",
        "以站源为单位精选排序，每个站源只上榜一次；线路详情收纳在站源下方。",
        "",
        "</div>",
        "",
        "  ".join(badges),
        "",
        f"> 🕒 **最近检测：** {checked_at}（北京时间）",
        f"> 🚀 **最快响应：** {ms(fastest)}　 ·　 📈 **平均响应：** {ms(avg_latency)}　 ·　 🛟 **备用线路：** {backup_total} 条",
        "",
        "## 📊 今日站源概况",
        "",
        "| 精选站源 | 可用线路 | 备用线路 | 线路可用率 | 多线路站源 |",
        "|:---:|:---:|:---:|:---:|:---:|",
        f"| **{source_total}** | **{len(available)}** | **{backup_total}** | **{availability}%** | **{protected_sources}** |",
        "",
        "## 🏆 站源精选排行榜",
        "",
        f"> 本次前三名：{top_text}",
        "",
        "排名以站源为单位：优先比较站源线路可用率，再比较最快响应、平均响应；线路数量仅作辅助参考。同一站源不会重复占榜。",
        "",
        *source_cards,
        "",
        "## 📥 获取站源",
        "",
        "- [打开完整站源列表](https://github.com/xycvip/tvbox-ysc-config/blob/main/source/api.json)",
        "- [复制订阅直达地址](https://raw.githubusercontent.com/xycvip/tvbox-ysc-config/main/source/api.json)",
        "",
        "## 🧭 榜单说明",
        "",
        "- **站源排名**：一个站源只占一个名次，不按单条线路拆分排名。",
        "- **线路详情**：展开站源即可查看它的主线路、备用线路和各自响应时间。",
        "- **过滤规则**：连接失败、超时、域名无法解析或返回非成功状态的线路，不写入订阅；全部线路失效的站源整体移除。",
        "- **响应时间**：从发起访问到服务器开始响应的时间，单位为毫秒（ms），通常越低越快。",
        "- **实际体验**：检测来自自动检测环境，不同地区、运营商和设备的实际速度可能不同。",
        "",
        "---",
        "",
        "<div align=\"center\">",
        "",
        "**持续更新 · 优选线路 · 畅快观影**",
        "",
        "</div>",
        "",
    ])

def main():
    response = requests.get(LIST_URL, headers=HEADERS, timeout=(15, 45))
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("single")
    if not isinstance(rows, list):
        raise RuntimeError("单仓列表接口没有返回 single 数组")

    merged = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < 2:
            continue
        full_name, url = str(row[0]).strip(), valid_url(row[1])
        if not CN_RE.search(full_name) or not url:
            continue
        display_name = short_name(base_name(full_name))
        if not display_name:
            continue
        item = merged.setdefault(display_name, {
            "id": make_id(display_name), "name": display_name,
            "urls": [], "primary_urls": [],
        })
        if url not in item["urls"]:
            item["urls"].append(url)
        if full_name.endswith(("主", "主站")) and url not in item["primary_urls"]:
            item["primary_urls"].append(url)

    result = []
    seen_ids = {}
    for item in merged.values():
        ordered_urls = item["primary_urls"] + [u for u in item["urls"] if u not in item["primary_urls"]]
        if item["id"] in seen_ids:
            target = seen_ids[item["id"]]
            for url in ordered_urls:
                if url not in target["urls"]:
                    target["urls"].append(url)
            continue
        record = {"id": item["id"], "name": item["name"], "urls": ordered_urls}
        seen_ids[item["id"]] = record
        result.append(record)

    targets = [
        {"name": source["name"], "url": url, "line_no": index}
        for source in result for index, url in enumerate(source["urls"], 1)
    ]
    checks = []
    with ThreadPoolExecutor(max_workers=16) as pool:
        futures = [pool.submit(check_line, target["name"], target["url"]) for target in targets]
        for future, target in zip(futures, targets):
            pass
        target_by_key = {(x["name"], x["url"]): x["line_no"] for x in targets}
        for future in as_completed(futures):
            item = future.result()
            item["line_no"] = target_by_key[(item["name"], item["url"])]
            checks.append(item)

    checked_at = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
    # 只保留 HTTP 200-399 的可用线路；完全失效的站源整体剔除。
    available_checks = [x for x in checks if x["available"] and x.get("status_code") is not None and 200 <= x["status_code"] < 400]
    filtered_sources = []
    filtered_checks = []
    for source in result:
        own = sorted(
            [x for x in available_checks if x["name"] == source["name"]],
            key=lambda x: x["line_no"],
        )
        if not own:
            continue
        source["urls"] = [x["url"] for x in own]
        source["line_count"] = len(own)
        source["available_count"] = len(own)
        source["best_latency_ms"] = min(x["latency_ms"] for x in own)
        source["avg_latency_ms"] = round(sum(x["latency_ms"] for x in own) / len(own))
        best = min(own, key=lambda x: x["latency_ms"])
        source["best_url"] = best["url"]
        filtered_sources.append(source)
        for line_no, item in enumerate(own, 1):
            item["line_no"] = line_no
            filtered_checks.append(item)

    result = filtered_sources
    checks = sorted(filtered_checks, key=lambda x: x["latency_ms"])
    for rank, item in enumerate(checks, 1):
        item["rank"] = rank

    # 订阅文件只写入可用站源和可用线路，字段保持 id/name/urls。
    api_result = [
        {"id": source["id"], "name": source["name"], "urls": source["urls"]}
        for source in result
    ]
    OUT.write_text(json.dumps(api_result, ensure_ascii=False, indent=2) + "\\n", encoding="utf-8")

    status = {
        "updated_at_beijing": checked_at,
        "source_count": len(result),
        "line_count": len(checks),
        "available_count": len(checks),
        "unavailable_count": 0,
        "sources": result,
        "lines": checks,
    }
    STATUS_OUT.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\\n", encoding="utf-8")
    README.write_text(build_readme(status, checked_at), encoding="utf-8")

    print(f"原始记录：{len(rows)}")
    print(f"收录站源：{len(result)}")
    print(f"收录线路：{len(checks)}")
    print("失效线路：已过滤，不写入订阅")
    print(f"更新时间（北京时间）：{checked_at}")


if __name__ == "__main__":
    main()
